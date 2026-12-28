"""ClipAtlas Studio — Native Windows 11 Desktop Entry (PyWebView + Edge WebView2).

Supports:
- `--smoke-check`: starts local backend server on a free loopback port,
  verifies `GET /api/health` returns HTTP 200 with `ok: true`, shuts down cleanly,
  and exits 0 (used by automated Win11 packaging & CI verification).
- Normal desktop launch: opens the main Google Material 3 window and manages
  a native Win11 frameless, transparent, always-on-top floating bilingual subtitle
  overlay with:
    * Logical HiDPI-safe screen/work-area geometry (never spawns off-screen on 125%-200% laptops)
    * Zero focus stealing (`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST` + `SW_SHOWNOACTIVATE`)
    * Win11 DWM borderless cleanup (`DWMWCP_DONOTROUND` + `DWMWA_COLOR_NONE`) & live titlebar dark mode
    * True mouse click-through lock (`WS_EX_LAYERED | WS_EX_TRANSPARENT`)
    * Global Win32 hotkeys (`Alt+Shift+S`, `Alt+Shift+L`, `Alt+Shift+T`, `Alt+Shift+Up`, `Alt+Shift+Down`)
    * Persistent position `(x, y)`, width preset (`680/900/1120px`), and rolling line count (`1`/`2`/`3`, default `2`)
    * Bottom-anchored dynamic Win11 auto-height resizing across 1/2/3 line modes
    * Multi-resolution Win11 taskbar/titlebar icon, single-instance mutex, and native file drag-and-drop
    * Clean teardown with zero orphan processes or leaked hotkeys.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

if not getattr(sys, "frozen", False):
    _APP_DIR = str(Path(__file__).resolve().parent)
    if _APP_DIR not in sys.path:
        sys.path.insert(0, _APP_DIR)

from backend import default_data_dir
from backend.server import ClipAtlasStudioServer, create_server

logger = logging.getLogger(__name__)

# ---------- Win32 Constants ----------
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_RESTORE = 9
LWA_ALPHA = 0x00000002

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_DONOTROUND = 1
DWMWA_COLOR_NONE = 0xFFFFFFFE

SPI_GETWORKAREA = 0x0030
ERROR_ALREADY_EXISTS = 183

MOD_ALT = 0x0001
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

VK_L = 0x4C
VK_S = 0x53
VK_T = 0x54
VK_UP = 0x26
VK_DOWN = 0x28

WM_QUIT = 0x0012
WM_HOTKEY = 0x0312

HOTKEY_TOGGLE_OVERLAY = 101
HOTKEY_TOGGLE_LOCK = 102
HOTKEY_TOGGLE_LIVE = 103
HOTKEY_HISTORY_PREV = 104
HOTKEY_HISTORY_NEXT = 105

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

OVERLAY_WIDTH_PRESETS: dict[str, int] = {
    "compact": 680,
    "standard": 900,
    "wide": 1120,
}

OVERLAY_HEIGHT_1LINE = 168
OVERLAY_HEIGHT_2LINE = 226
OVERLAY_HEIGHT_3LINE = 284
DEFAULT_OVERLAY_LINES = 2
APP_USER_MODEL_ID = "ClipAtlas.Studio.Desktop"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\ClipAtlasStudioSingleInstance"
MAIN_WINDOW_TITLE = "ClipAtlas Studio"


def _resolve_resource_root() -> Path:
    """Resolve asset root cleanly for both PyInstaller --onedir and source runs."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            meipass_path = Path(meipass)
            if (meipass_path / "ui").is_dir():
                return meipass_path
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "ui").is_dir():
            return exe_dir
        if meipass:
            return Path(meipass)
        return exe_dir
    return Path(__file__).resolve().parent


def _resolve_icon_path(root_dir: Path) -> Path | None:
    """Locate bundled custom multi-resolution .ico icon if present."""
    candidates = [
        root_dir / "assets" / "clip_atlas_studio.ico",
        root_dir / "clip_atlas_studio.ico",
    ]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir / "assets" / "clip_atlas_studio.ico",
                exe_dir / "_internal" / "assets" / "clip_atlas_studio.ico",
            ]
        )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _bootstrap_bundled_binaries(root_dir: Path) -> None:
    """Prepend bundled ffmpeg/ffprobe directory to PATH when running frozen."""
    candidates = [root_dir, root_dir / "bin"]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir, exe_dir / "_internal"])

    current_path = os.environ.get("PATH", "")
    prepend: list[str] = []
    for folder in candidates:
        if folder.is_dir() and (folder / "ffmpeg.exe").is_file():
            folder_str = str(folder)
            if folder_str not in current_path and folder_str not in prepend:
                prepend.append(folder_str)
    if prepend:
        os.environ["PATH"] = os.pathsep.join(prepend) + os.pathsep + current_path


def _set_win11_app_user_model_id() -> None:
    """Bind process to a stable Win11 AppUserModelID for crisp taskbar grouping/icon."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


class _SingleInstanceGuard:
    """Win32 named mutex preventing duplicate desktop instances (skipped in --smoke-check)."""

    def __init__(self, name: str = SINGLE_INSTANCE_MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            handle = kernel32.CreateMutexW(None, False, self._name)
            err = ctypes.get_last_error()
            if handle:
                self._handle = int(handle)
            if err == ERROR_ALREADY_EXISTS:
                self._focus_existing_window()
                return False
            return True
        except Exception:
            return True

    @staticmethod
    def _focus_existing_window() -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            user32.FindWindowW.restype = wintypes.HWND
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            hwnd = user32.FindWindowW(None, MAIN_WINDOW_TITLE)
            if hwnd:
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def release(self) -> None:
        if sys.platform != "win32" or not self._handle:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle(wintypes.HANDLE(self._handle))
        except Exception:
            pass
        self._handle = None


def _wait_for_health(base_url: str, timeout_s: float = 10.0) -> dict[str, Any]:
    """Poll `/api/health` until ready or raise RuntimeError."""
    health_url = f"{base_url.rstrip('/')}/api/health"
    deadline = time.monotonic() + timeout_s
    last_error = "timeout"

    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        return payload
                    last_error = f"unexpected payload: {payload!r}"
                else:
                    last_error = f"HTTP {resp.status}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)
        time.sleep(0.1)

    raise RuntimeError(f"Backend health check failed at {health_url}: {last_error}")


def _get_system_dpi_scale() -> float:
    """Return Windows system DPI scale factor (e.g., 1.0, 1.25, 1.5, 2.0)."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            if hasattr(user32, "GetDpiForSystem"):
                dpi = int(user32.GetDpiForSystem())
                if dpi >= 96:
                    return dpi / 96.0
        except Exception:
            pass
    return 1.0


def _get_primary_work_area_logical() -> tuple[int, int, int, int]:
    """Return primary monitor taskbar-safe work area (left, top, width, height) in LOGICAL px.

    Crucial on HiDPI Win11 laptops (125%/150%/200%): pywebview 6.2.1's winforms
    backend multiplies `initial_x`/`initial_y` by `self._scale`, so passing physical
    pixels from `GetSystemMetrics` spawns the overlay off-screen!
    """
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            rect = wintypes.RECT()
            if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                scale = _get_system_dpi_scale()
                left = int(round(rect.left / scale))
                top = int(round(rect.top / scale))
                width = int(round((rect.right - rect.left) / scale))
                height = int(round((rect.bottom - rect.top) / scale))
                if width > 320 and height > 240:
                    return left, top, width, height
        except Exception:
            pass
    sw, sh = _get_primary_screen_size()
    return 0, 0, sw, max(240, sh - 48)


def _get_primary_screen_size() -> tuple[int, int]:
    """Return (width, height) of the Windows primary monitor in LOGICAL pixels."""
    try:
        import webview

        screens = getattr(webview, "screens", None) or []
        if screens:
            s0 = screens[0]
            w = int(getattr(s0, "width", 0) or 0)
            h = int(getattr(s0, "height", 0) or 0)
            if w > 320 and h > 240:
                return w, h
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            scale = _get_system_dpi_scale()
            width = int(round(int(user32.GetSystemMetrics(SM_CXSCREEN)) / scale))
            height = int(round(int(user32.GetSystemMetrics(SM_CYSCREEN)) / scale))
            if width > 320 and height > 240:
                return width, height
        except Exception:
            pass
    return 1920, 1080


def _get_virtual_screen_rect_logical() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the Windows virtual desktop in LOGICAL pixels."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            scale = _get_system_dpi_scale()
            vx = int(round(int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)) / scale))
            vy = int(round(int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)) / scale))
            vw = int(round(int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)) / scale))
            vh = int(round(int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)) / scale))
            if vw > 320 and vh > 240:
                return vx, vy, vw, vh
        except Exception:
            pass
    sw, sh = _get_primary_screen_size()
    return 0, 0, sw, sh


def _normalize_width_preset(raw: Any) -> tuple[str, int]:
    """Normalize overlay width preset name or pixel value into (preset_name, width_px)."""
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in OVERLAY_WIDTH_PRESETS:
            return key, OVERLAY_WIDTH_PRESETS[key]
        try:
            raw = int(float(key))
        except ValueError:
            return "standard", OVERLAY_WIDTH_PRESETS["standard"]

    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        px = int(round(raw))
        if px <= 760:
            return "compact", OVERLAY_WIDTH_PRESETS["compact"]
        if px >= 1020:
            return "wide", OVERLAY_WIDTH_PRESETS["wide"]
        return "standard", OVERLAY_WIDTH_PRESETS["standard"]

    return "standard", OVERLAY_WIDTH_PRESETS["standard"]


def _normalize_overlay_lines(raw: Any, default: int = DEFAULT_OVERLAY_LINES) -> int:
    """Normalize overlay rolling line count into 1, 2, or 3 (default 2)."""
    try:
        n = int(round(float(raw)))
    except (TypeError, ValueError):
        return default
    if n <= 1:
        return 1
    if n >= 3:
        return 3
    return 2


def _overlay_height_for_lines(lines: int) -> int:
    norm = _normalize_overlay_lines(lines)
    if norm == 1:
        return OVERLAY_HEIGHT_1LINE
    if norm == 3:
        return OVERLAY_HEIGHT_3LINE
    return OVERLAY_HEIGHT_2LINE


class _Win32WindowController:
    """Safe Win32 ctypes wrapper for non-activating topmost, click-through, and DWM attributes."""

    def __init__(self) -> None:
        self._is_win32 = sys.platform == "win32"
        self._added_layered_handles: set[int] = set()
        if self._is_win32:
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            try:
                self._dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
                self._dwmapi.DwmSetWindowAttribute.argtypes = [
                    wintypes.HWND,
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                ]
                self._dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
            except Exception:
                self._dwmapi = None

            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            self._get_wl = (
                self._user32.GetWindowLongPtrW
                if is_64 and hasattr(self._user32, "GetWindowLongPtrW")
                else self._user32.GetWindowLongW
            )
            self._set_wl = (
                self._user32.SetWindowLongPtrW
                if is_64 and hasattr(self._user32, "SetWindowLongPtrW")
                else self._user32.SetWindowLongW
            )
            self._get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
            self._get_wl.restype = ctypes.c_ssize_t
            self._set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            self._set_wl.restype = ctypes.c_ssize_t

            self._user32.IsWindow.argtypes = [wintypes.HWND]
            self._user32.IsWindow.restype = wintypes.BOOL
            self._user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            self._user32.FindWindowW.restype = wintypes.HWND
            self._user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            self._user32.ShowWindow.restype = wintypes.BOOL
            self._user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            self._user32.SetWindowPos.restype = wintypes.BOOL
            self._user32.SetLayeredWindowAttributes.argtypes = [
                wintypes.HWND,
                wintypes.COLORREF,
                ctypes.c_ubyte,
                wintypes.DWORD,
            ]
            self._user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        else:
            self._user32 = None
            self._dwmapi = None
            self._get_wl = None
            self._set_wl = None

    def resolve_hwnd(self, window: Any) -> int | None:
        """Resolve a valid Win32 HWND from a PyWebView Window object."""
        if not self._is_win32 or window is None or self._user32 is None:
            return None

        hwnd: int | None = None
        native = getattr(window, "native", None)
        if native is not None:
            handle = getattr(native, "Handle", None)
            if handle is not None:
                for attr in ("ToInt64", "ToInt32"):
                    fn = getattr(handle, attr, None)
                    if callable(fn):
                        try:
                            hwnd = int(fn())
                            if hwnd:
                                break
                        except Exception:
                            pass
                if not hwnd:
                    try:
                        hwnd = int(handle)
                    except Exception:
                        hwnd = None

        if not hwnd:
            title = getattr(window, "title", None) or getattr(window, "_title", None)
            if isinstance(title, str) and title.strip():
                try:
                    found = self._user32.FindWindowW(None, title)
                    if found:
                        hwnd = int(found)
                except Exception:
                    hwnd = None

        if hwnd and hwnd > 0:
            try:
                if self._user32.IsWindow(wintypes.HWND(hwnd)):
                    return hwnd
            except Exception:
                return None
        return None

    def set_dwm_attr(self, hwnd: int, attr: int, value: int) -> None:
        if self._dwmapi is None or not hwnd:
            return
        try:
            c_val = ctypes.c_uint32(value & 0xFFFFFFFF)
            self._dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(attr),
                ctypes.byref(c_val),
                wintypes.DWORD(ctypes.sizeof(c_val)),
            )
        except Exception:
            pass

    def set_titlebar_theme(self, window: Any, theme: str) -> bool:
        """Update Win11 immersive dark/light titlebar attribute live."""
        hwnd = self.resolve_hwnd(window)
        if hwnd is None:
            return False
        self.set_dwm_attr(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if theme == "dark" else 0)
        return True

    def hide_from_taskbar(self, window: Any) -> None:
        """Best-effort WinForms ShowInTaskbar = False so overlay stays out of Alt-Tab."""
        if not self._is_win32 or window is None:
            return
        native = getattr(window, "native", None)
        if native is None:
            return
        try:

            def _apply() -> None:
                try:
                    native.ShowInTaskbar = False
                    native.TopMost = True
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                from System import Action

                native.Invoke(Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def apply_overlay_styles(self, window: Any, *, locked: bool) -> bool:
        """Apply WS_EX_NOACTIVATE + WS_EX_TOPMOST + WS_EX_TOOLWINDOW (+ click-through + DWM).

        IMPORTANT: Never mutate WinForms `Form.ShowInTaskbar` here — in .NET WinForms,
        changing `ShowInTaskbar` destroys and recreates the native HWND mid-initialization,
        which aborts Edge WebView2 `CreateCoreWebView2ControllerAsync` with `0x80004004`!
        Setting `WS_EX_TOOLWINDOW` and clearing `WS_EX_APPWINDOW` via `SetWindowLongW`
        hides the overlay from the taskbar & Alt+Tab cleanly without recreating the HWND.
        """
        hwnd = self.resolve_hwnd(window)
        if hwnd is None or self._user32 is None or self._get_wl is None or self._set_wl is None:
            return False

        try:
            hwnd_ptr = wintypes.HWND(hwnd)
            current = int(self._get_wl(hwnd_ptr, GWL_EXSTYLE))
            had_layered = bool(current & WS_EX_LAYERED)

            updated = (
                current | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW
            ) & ~WS_EX_APPWINDOW
            if locked:
                updated |= WS_EX_LAYERED | WS_EX_TRANSPARENT
                if not had_layered:
                    self._added_layered_handles.add(hwnd)
            else:
                updated &= ~WS_EX_TRANSPARENT
                if hwnd in self._added_layered_handles:
                    updated &= ~WS_EX_LAYERED
                    self._added_layered_handles.discard(hwnd)

            self._set_wl(hwnd_ptr, GWL_EXSTYLE, ctypes.c_ssize_t(updated))

            if locked and not had_layered:
                self._user32.SetLayeredWindowAttributes(hwnd_ptr, 0, 255, LWA_ALPHA)

            # Strip Win11 default DWM ghost border/frame around transparent frameless overlay.
            self.set_dwm_attr(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_DONOTROUND)
            self.set_dwm_attr(hwnd, DWMWA_BORDER_COLOR, DWMWA_COLOR_NONE)

            self._user32.SetWindowPos(
                hwnd_ptr,
                wintypes.HWND(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
            return True
        except Exception as exc:
            logger.debug("apply_overlay_styles failed: %s", exc)
            return False

    def show_no_activate(self, window: Any, *, locked: bool) -> bool:
        """Show overlay topmost without stealing focus from fullscreen video players."""
        hwnd = self.resolve_hwnd(window)
        if hwnd is None or self._user32 is None:
            return False
        try:
            self.apply_overlay_styles(window, locked=locked)
            hwnd_ptr = wintypes.HWND(hwnd)
            self._user32.ShowWindow(hwnd_ptr, SW_SHOWNOACTIVATE)
            self._user32.SetWindowPos(
                hwnd_ptr,
                wintypes.HWND(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            return True
        except Exception as exc:
            logger.debug("show_no_activate failed: %s", exc)
            return False

    def hide_window(self, window: Any) -> bool:
        """Hide overlay cleanly via Win32 ShowWindow(SW_HIDE)."""
        hwnd = self.resolve_hwnd(window)
        if hwnd is None or self._user32 is None:
            return False
        try:
            self._user32.ShowWindow(wintypes.HWND(hwnd), SW_HIDE)
            return True
        except Exception:
            return False


class GlobalHotkeyManager:
    """Dedicated Win32 message-loop thread managing global hotkeys cleanly."""

    HOTKEY_SPECS: tuple[tuple[int, str, int, int], ...] = (
        (HOTKEY_TOGGLE_OVERLAY, "Alt+Shift+S", MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_S),
        (HOTKEY_TOGGLE_LOCK, "Alt+Shift+L", MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_L),
        (HOTKEY_TOGGLE_LIVE, "Alt+Shift+T", MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_T),
        (HOTKEY_HISTORY_PREV, "Alt+Shift+Up", MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_UP),
        (HOTKEY_HISTORY_NEXT, "Alt+Shift+Down", MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_DOWN),
    )

    def __init__(self, callbacks: dict[int, Callable[[], None]]) -> None:
        self._callbacks = dict(callbacks)
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._stop_requested = threading.Event()
        self._lock = threading.Lock()
        self._registered: dict[str, bool] = {label: False for _, label, _, _ in self.HOTKEY_SPECS}

    def status(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._registered)

    def start(self) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._ready.clear()
            self._stop_requested.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="clipatlas-win32-hotkeys",
                daemon=True,
            )
            self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        self._stop_requested.set()
        with self._lock:
            tid = self._thread_id
            thread = self._thread
        if tid:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(wintypes.DWORD(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.5)
        with self._lock:
            self._thread = None
            self._thread_id = None

    def _run_loop(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        tid = int(kernel32.GetCurrentThreadId())
        with self._lock:
            self._thread_id = tid

        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        registered_ids: list[int] = []
        try:
            for hk_id, label, mods, vk in self.HOTKEY_SPECS:
                ok = bool(user32.RegisterHotKey(None, hk_id, mods, vk))
                with self._lock:
                    self._registered[label] = ok
                if ok:
                    registered_ids.append(hk_id)
                else:
                    logger.warning(
                        "Failed to register global hotkey %s (err=%s)",
                        label,
                        ctypes.get_last_error(),
                    )

            self._ready.set()

            while not self._stop_requested.is_set():
                ret = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    cb = self._callbacks.get(hk_id)
                    if cb is not None:
                        threading.Thread(
                            target=self._safe_invoke,
                            args=(cb,),
                            name=f"hotkey-dispatch-{hk_id}",
                            daemon=True,
                        ).start()
        finally:
            for hk_id in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
            with self._lock:
                for _, label, _, _ in self.HOTKEY_SPECS:
                    self._registered[label] = False
            self._ready.set()

    @staticmethod
    def _safe_invoke(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as exc:
            logger.debug("Global hotkey callback failed: %s", exc)


class DesktopBridge:
    """JS-to-Python bridge exposed to PyWebView windows (`window.pywebview.api`)."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._lock = threading.RLock()
        self._win32 = _Win32WindowController()
        self._main_window: Any = None
        self._overlay_window: Any = None
        self._overlay_visible = False
        self._overlay_locked = False
        self._overlay_width_preset = "standard"
        self._overlay_width_px = OVERLAY_WIDTH_PRESETS["standard"]
        self._overlay_lines = DEFAULT_OVERLAY_LINES
        self._overlay_x: int | None = None
        self._overlay_y: int | None = None
        self._pos_save_timer: threading.Timer | None = None
        self._shutting_down = False
        self._hotkeys: GlobalHotkeyManager | None = None

    def bind_main_window(self, window: Any) -> None:
        self._main_window = window
        try:
            window.events.loaded += self._on_main_loaded
        except Exception:
            pass

    def bind_hotkeys(self, manager: GlobalHotkeyManager) -> None:
        self._hotkeys = manager

    def _on_main_loaded(self) -> None:
        """Attach native PyWebView file drag-and-drop bridge for full Windows file paths."""
        main = self._main_window
        if main is None:
            return
        try:
            dom = getattr(main, "dom", None)
            doc = getattr(dom, "document", None) if dom is not None else None
            events = getattr(doc, "events", None) if doc is not None else None
            if events is not None and hasattr(events, "drop"):
                events.drop += self._on_main_dom_drop
        except Exception as exc:
            logger.debug("Could not attach native DOM drop listener: %s", exc)

    def _on_main_dom_drop(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        dt = event.get("dataTransfer")
        if not isinstance(dt, dict):
            return
        raw_files = dt.get("files")
        if not isinstance(raw_files, list):
            return
        paths: list[str] = []
        for item in raw_files:
            if isinstance(item, dict):
                full_path = item.get("pywebviewFullPath") or item.get("path")
                if isinstance(full_path, str) and full_path.strip():
                    paths.append(full_path.strip())
        if not paths:
            return
        self._dispatch_js(self._main_window, "clipatlas-file-drop", {"paths": paths})

    def _http_json(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: float = 3.0,
    ) -> dict[str, Any] | None:
        url = f"{self._base_url}{path}"
        data = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        )
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            logger.debug("Bridge HTTP %s %s failed: %s", method, path, exc)
            return None

    def _persist_settings_async(self, patch: dict[str, Any]) -> None:
        if self._shutting_down:
            return
        threading.Thread(
            target=self._http_json,
            args=("/api/settings",),
            kwargs={"method": "POST", "payload": patch, "timeout": 3.0},
            name="overlay-settings-persist",
            daemon=True,
        ).start()

    def _hydrate_overlay_settings(self) -> None:
        cfg = self._http_json("/api/settings", method="GET", timeout=2.5)
        if not cfg:
            return
        preset, px = _normalize_width_preset(cfg.get("overlay_width"))
        lines = _normalize_overlay_lines(cfg.get("overlay_lines", DEFAULT_OVERLAY_LINES))
        locked = bool(cfg.get("overlay_locked", False))
        raw_x = cfg.get("overlay_x")
        raw_y = cfg.get("overlay_y")
        saved_x = (
            int(raw_x) if isinstance(raw_x, (int, float)) and not isinstance(raw_x, bool) else None
        )
        saved_y = (
            int(raw_y) if isinstance(raw_y, (int, float)) and not isinstance(raw_y, bool) else None
        )

        with self._lock:
            self._overlay_width_preset = preset
            self._overlay_width_px = px
            self._overlay_lines = lines
            self._overlay_locked = locked
            self._overlay_x = saved_x
            self._overlay_y = saved_y

    def _default_overlay_geometry(self) -> tuple[int, int, int, int]:
        wa_left, wa_top, wa_w, wa_h = _get_primary_work_area_logical()
        with self._lock:
            target_w = self._overlay_width_px
            lines = self._overlay_lines
        ov_w = min(target_w, max(480, wa_w - 64))
        ov_h = _overlay_height_for_lines(lines)
        ov_x = wa_left + max(0, (wa_w - ov_w) // 2)
        ov_y = wa_top + max(0, wa_h - ov_h - 32)
        return ov_x, ov_y, ov_w, ov_h

    def _compute_overlay_geometry(self) -> tuple[int, int, int, int]:
        def_x, def_y, ov_w, ov_h = self._default_overlay_geometry()
        vx, vy, vw, vh = _get_virtual_screen_rect_logical()
        with self._lock:
            saved_x = self._overlay_x
            saved_y = self._overlay_y

        if saved_x is not None and saved_y is not None:
            min_x = vx - ov_w + 140
            max_x = vx + vw - 140
            min_y = vy
            max_y = vy + vh - 60
            if min_x <= saved_x <= max_x and min_y <= saved_y <= max_y:
                return saved_x, saved_y, ov_w, ov_h

        return def_x, def_y, ov_w, ov_h

    def mark_shutting_down(self) -> None:
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
            timer = self._pos_save_timer
            self._pos_save_timer = None
            overlay = self._overlay_window
            self._overlay_window = None
            self._overlay_visible = False
            hotkeys = self._hotkeys
            self._hotkeys = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if hotkeys is not None:
            try:
                hotkeys.stop()
            except Exception:
                pass
        if overlay is not None:
            try:
                overlay.destroy()
            except Exception:
                pass

    def _dispatch_js(self, window: Any, event_name: str, detail: dict[str, Any]) -> None:
        if window is None or self._shutting_down:
            return
        detail_json = json.dumps(detail, ensure_ascii=False)
        script = (
            f"window.dispatchEvent(new CustomEvent({json.dumps(event_name)}, "
            f"{{ detail: {detail_json} }}));"
        )
        try:
            window.evaluate_js(script)
        except Exception:
            pass

    def _broadcast_overlay_state(self) -> None:
        state = self.get_overlay_state()
        self._dispatch_js(self._main_window, "clipatlas-overlay-state", state)
        self._dispatch_js(self._overlay_window, "clipatlas-overlay-state", state)

    def _on_overlay_shown(self) -> None:
        with self._lock:
            overlay = self._overlay_window
            locked = self._overlay_locked
        if overlay is None:
            return
        self._win32.apply_overlay_styles(overlay, locked=locked)
        # Re-apply briefly after EdgeChromium transparent init settles (counters edgechromium.py Activate).
        for delay in (0.15, 0.45):
            t = threading.Timer(delay, self._reapply_overlay_styles_safe)
            t.daemon = True
            t.start()

    def _reapply_overlay_styles_safe(self) -> None:
        with self._lock:
            if self._shutting_down or not self._overlay_visible:
                return
            overlay = self._overlay_window
            locked = self._overlay_locked
        if overlay is not None:
            self._win32.apply_overlay_styles(overlay, locked=locked)

    def _on_overlay_moved(self, x: int, y: int) -> None:
        with self._lock:
            if self._shutting_down or not self._overlay_visible:
                return
            self._overlay_x = int(x)
            self._overlay_y = int(y)
            if self._pos_save_timer is not None:
                self._pos_save_timer.cancel()
            timer = threading.Timer(0.45, self._flush_saved_position)
            timer.daemon = True
            self._pos_save_timer = timer
            timer.start()

    def _flush_saved_position(self) -> None:
        with self._lock:
            self._pos_save_timer = None
            if self._shutting_down or self._overlay_x is None or self._overlay_y is None:
                return
            x, y = self._overlay_x, self._overlay_y
        self._persist_settings_async({"overlay_x": x, "overlay_y": y})

    def _on_overlay_closing(self) -> bool:
        """Hide overlay instead of destroying it unless the app is exiting."""
        with self._lock:
            if self._shutting_down:
                return True
            self._overlay_visible = False
            overlay = self._overlay_window
        if overlay is not None:
            if not self._win32.hide_window(overlay):
                try:
                    overlay.hide()
                except Exception:
                    pass
        self._broadcast_overlay_state()
        return False

    def set_window_theme(self, theme: str) -> dict[str, Any]:
        """Update Win11 DWM immersive dark/light titlebar attribute live."""
        norm = "dark" if str(theme).strip().lower() == "dark" else "light"
        ok = self._win32.set_titlebar_theme(self._main_window, norm)
        return {"ok": True, "applied": ok, "theme": norm}

    def get_hotkey_status(self) -> dict[str, bool]:
        if self._hotkeys is None:
            return {
                "Alt+Shift+S": False,
                "Alt+Shift+L": False,
                "Alt+Shift+T": False,
                "Alt+Shift+Up": False,
                "Alt+Shift+Down": False,
            }
        return self._hotkeys.status()

    def get_overlay_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "visible": self._overlay_visible,
                "locked": self._overlay_locked,
                "width_preset": self._overlay_width_preset,
                "width_px": self._overlay_width_px,
                "lines": self._overlay_lines,
                "height_px": _overlay_height_for_lines(self._overlay_lines),
                "hotkeys": self.get_hotkey_status(),
            }

    def scrub_overlay_history(self, direction: str) -> dict[str, Any]:
        """Dispatch history scrub event (prev/next) to the floating overlay even when click-through locked."""
        norm_dir = (
            "prev" if str(direction).strip().lower() in ("prev", "up", "back", "-1") else "next"
        )
        with self._lock:
            overlay = self._overlay_window
            visible = self._overlay_visible
        if overlay is not None and visible:
            self._dispatch_js(overlay, "clipatlas-overlay-history", {"direction": norm_dir})
            return {"ok": True, "direction": norm_dir, "dispatched": True}
        return {"ok": True, "direction": norm_dir, "dispatched": False}

    def toggle_overlay(self, show: bool | None = None) -> dict[str, Any]:
        """Create, show (without stealing focus), or hide the floating subtitle overlay."""
        import webview

        with self._lock:
            target = (not self._overlay_visible) if show is None else bool(show)
            overlay = self._overlay_window

        if target:
            if overlay is None:
                self._hydrate_overlay_settings()
                ov_x, ov_y, ov_w, ov_h = self._compute_overlay_geometry()

                overlay = webview.create_window(
                    title="ClipAtlas 实时字幕",
                    url=f"{self._base_url}/overlay",
                    js_api=self,
                    width=ov_w,
                    height=ov_h,
                    x=ov_x,
                    y=ov_y,
                    frameless=True,
                    on_top=True,
                    transparent=True,
                    shadow=False,
                    focus=False,
                    resizable=True,
                    easy_drag=False,
                    min_size=(480, 132),
                )
                overlay.events.closing += self._on_overlay_closing
                overlay.events.shown += self._on_overlay_shown
                overlay.events.loaded += self._on_overlay_shown
                overlay.events.moved += self._on_overlay_moved
                with self._lock:
                    self._overlay_window = overlay
                    self._overlay_visible = True
            else:
                with self._lock:
                    locked = self._overlay_locked
                if not self._win32.show_no_activate(overlay, locked=locked):
                    try:
                        overlay.show()
                    except Exception:
                        pass
                with self._lock:
                    self._overlay_visible = True
        else:
            if overlay is not None:
                if not self._win32.hide_window(overlay):
                    try:
                        overlay.hide()
                    except Exception:
                        pass
            with self._lock:
                self._overlay_visible = False

        self._broadcast_overlay_state()
        return {"ok": True, **self.get_overlay_state()}

    def set_overlay_click_through(self, locked: bool | None = None) -> dict[str, Any]:
        """Toggle or set true Win32 mouse click-through lock (`WS_EX_LAYERED | WS_EX_TRANSPARENT`)."""
        with self._lock:
            target_locked = (not self._overlay_locked) if locked is None else bool(locked)
            self._overlay_locked = target_locked
            overlay = self._overlay_window
            visible = self._overlay_visible

        if overlay is not None and visible:
            self._win32.apply_overlay_styles(overlay, locked=target_locked)

        self._persist_settings_async({"overlay_locked": target_locked})
        self._broadcast_overlay_state()
        return {"ok": True, **self.get_overlay_state()}

    def resize_overlay_preset(
        self,
        width: str | int | None = None,
        lines: int | None = None,
    ) -> dict[str, Any]:
        """Smoothly resize overlay width/lines while keeping its bottom anchor aligned on-screen."""
        wa_left, wa_top, wa_w, wa_h = _get_primary_work_area_logical()
        vx, vy, vw, vh = _get_virtual_screen_rect_logical()

        with self._lock:
            old_w = min(self._overlay_width_px, max(480, wa_w - 64))
            old_h = _overlay_height_for_lines(self._overlay_lines)
            if width is not None:
                norm_preset, target_px = _normalize_width_preset(width)
                self._overlay_width_preset = norm_preset
                self._overlay_width_px = target_px
            if lines is not None:
                self._overlay_lines = _normalize_overlay_lines(lines)

            target_px = self._overlay_width_px
            norm_lines = self._overlay_lines
            clamped_w = min(target_px, max(480, wa_w - 64))
            new_h = _overlay_height_for_lines(norm_lines)
            overlay = self._overlay_window
            visible = self._overlay_visible
            locked = self._overlay_locked
            cur_x = self._overlay_x
            cur_y = self._overlay_y

        persist_patch: dict[str, Any] = {}
        if width is not None:
            persist_patch["overlay_width"] = target_px
        if lines is not None:
            persist_patch["overlay_lines"] = norm_lines

        if overlay is not None:
            try:
                # Resolve current logical anchor if not yet moved by user
                if cur_x is None or cur_y is None:
                    cur_x = wa_left + max(0, (wa_w - old_w) // 2)
                    cur_y = wa_top + max(0, wa_h - old_h - 32)

                # Preserve horizontal center and bottom anchor so growing 1->2->3 lines expands UPWARD
                new_x = cur_x + (old_w - clamped_w) // 2
                new_y = cur_y + (old_h - new_h)

                min_x = vx
                max_x = max(vx, vx + vw - clamped_w)
                min_y = vy
                max_y = max(vy, vy + vh - new_h)
                new_x = max(min_x, min(max_x, new_x))
                new_y = max(min_y, min(max_y, new_y))

                overlay.resize(clamped_w, new_h)
                overlay.move(new_x, new_y)
                with self._lock:
                    self._overlay_x = new_x
                    self._overlay_y = new_y
                if visible:
                    self._win32.apply_overlay_styles(overlay, locked=locked)
            except Exception as exc:
                logger.debug("Overlay preset resize failed: %s", exc)

        if persist_patch:
            self._persist_settings_async(persist_patch)
        self._broadcast_overlay_state()
        return {"ok": True, **self.get_overlay_state()}

    def set_overlay_width_preset(self, preset: str | int) -> dict[str, Any]:
        """Resize overlay cleanly to compact (680px), standard (900px), or wide (1120px)."""
        return self.resize_overlay_preset(width=preset, lines=None)

    def resize_overlay_width(self, width: int | str) -> dict[str, Any]:
        """Alias for `set_overlay_width_preset`."""
        return self.resize_overlay_preset(width=width, lines=None)

    def reset_overlay_position(self) -> dict[str, Any]:
        """Reset floating subtitle overlay back to bottom-center of primary monitor work area."""
        ov_x, ov_y, ov_w, ov_h = self._default_overlay_geometry()
        with self._lock:
            self._overlay_x = ov_x
            self._overlay_y = ov_y
            overlay = self._overlay_window
            visible = self._overlay_visible
            locked = self._overlay_locked

        if overlay is not None:
            try:
                overlay.resize(ov_w, ov_h)
                overlay.move(ov_x, ov_y)
                if visible:
                    self._win32.apply_overlay_styles(overlay, locked=locked)
            except Exception as exc:
                logger.debug("Overlay reset_position failed: %s", exc)

        self._persist_settings_async({"overlay_x": None, "overlay_y": None})
        self._broadcast_overlay_state()
        return {"ok": True, "x": ov_x, "y": ov_y, "width": ov_w, "height": ov_h}

    def set_overlay_lines(self, lines: int) -> dict[str, Any]:
        """Switch overlay between 1-line, 2-line, and 3-line rolling teleprompter heights."""
        return self.resize_overlay_preset(width=None, lines=lines)

    def toggle_live_from_hotkey(self) -> dict[str, Any]:
        """Global hotkey handler (Alt+Shift+T) to start or stop live translation."""
        hist = self._http_json("/api/live/history", method="GET", timeout=3.0)
        is_running = bool(hist and hist.get("running"))
        if is_running:
            res = self._http_json("/api/live/stop", method="POST", payload={}, timeout=5.0)
            return {"ok": bool(res), "running": False}
        res = self._http_json(
            "/api/live/start",
            method="POST",
            payload={"source_mode": "loopback"},
            timeout=5.0,
        )
        return {"ok": bool(res and res.get("ok")), "running": bool(res and res.get("running"))}

    def _open_file_dialog_type(self) -> Any:
        import webview

        if hasattr(webview, "FileDialog"):
            return webview.FileDialog.OPEN
        return webview.OPEN_DIALOG

    def pick_media_file(self) -> dict[str, Any]:
        """Open native Windows 11 file picker for local video/audio/subtitle."""
        if self._main_window is None:
            return {"ok": False, "path": None}
        dialog_type = self._open_file_dialog_type()
        file_types = (
            "媒体与字幕文件 (*.mp4;*.mkv;*.webm;*.mov;*.mp3;*.m4a;*.wav;*.vtt;*.srt;*.ass)",
            "所有文件 (*.*)",
        )
        result = self._main_window.create_file_dialog(
            dialog_type,
            allow_multiple=False,
            file_types=file_types,
        )
        if result and len(result) > 0:
            return {"ok": True, "path": str(result[0])}
        return {"ok": True, "path": None}

    def pick_subtitle_files(self) -> dict[str, Any]:
        """Open native Windows 11 multi-file picker for external subtitles."""
        if self._main_window is None:
            return {"ok": False, "paths": []}
        dialog_type = self._open_file_dialog_type()
        file_types = (
            "字幕文件 (*.vtt;*.srt;*.ass)",
            "所有文件 (*.*)",
        )
        result = self._main_window.create_file_dialog(
            dialog_type,
            allow_multiple=True,
            file_types=file_types,
        )
        paths = [str(p) for p in result] if result else []
        return {"ok": True, "paths": paths}

    def open_path_in_explorer(self, path_str: str) -> dict[str, Any]:
        """Reveal a generated HTML book or directory in Windows File Explorer."""
        target = Path(path_str).resolve()
        if not target.exists():
            return {"ok": False, "error": f"路径不存在: {target}"}
        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", f"/select,{target}"])
            else:
                os.startfile(str(target))
        else:
            webbrowser.open(target.as_uri())
        return {"ok": True}

    def open_in_browser(self, target: str) -> dict[str, Any]:
        """Open generated HTML file or safe local/https URL in the default browser."""
        raw = (target or "").strip()
        if not raw or any(ord(ch) < 0x20 for ch in raw):
            return {"ok": False, "error": "无效路径"}
        if raw.startswith(("\\\\", "//")):
            return {"ok": False, "error": f"不允许打开网络共享或协议相对路径: {raw}"}
        if raw.startswith("/"):
            webbrowser.open(f"{self._base_url}{raw}")
            return {"ok": True}
        parsed = urllib.parse.urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme in {"http", "https"}:
            try:
                _ = parsed.port
            except ValueError:
                return {"ok": False, "error": f"无效链接: {raw}"}
            host = (parsed.hostname or "").lower()
            if not host or parsed.username is not None or parsed.password is not None:
                return {"ok": False, "error": f"不安全链接: {raw}"}
            if scheme == "https" or host in {"127.0.0.1", "localhost", "::1"}:
                webbrowser.open(raw)
                return {"ok": True}
            return {"ok": False, "error": f"仅允许打开 https:// 或本机地址: {raw}"}
        if scheme and len(scheme) > 1:
            return {"ok": False, "error": f"不支持的链接协议: {scheme}://"}
        path = Path(raw).resolve()
        if str(path).startswith("\\\\") or path.drive.startswith("\\\\"):
            return {"ok": False, "error": f"不允许打开网络共享路径: {raw}"}
        if not path.is_file():
            return {"ok": False, "error": f"文件不存在: {path}"}
        if path.suffix.lower() not in {".html", ".htm"}:
            return {"ok": False, "error": f"仅允许在浏览器中打开 HTML 文件: {path.name}"}
        webbrowser.open(path.as_uri())
        return {"ok": True}


def run_smoke_check(ui_dir: Path) -> int:
    """Start server on ephemeral loopback port, verify `/api/health`, and exit."""
    server: ClipAtlasStudioServer | None = None
    try:
        server = create_server(host="127.0.0.1", port=0, ui_dir=ui_dir)
        base_url = server.start_in_thread()
        health = _wait_for_health(base_url, timeout_s=10.0)
        print(
            json.dumps(
                {"smoke_check": "ok", "base_url": base_url, "health": health},
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps({"smoke_check": "failed", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    finally:
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass


def _write_crash_log(exc: BaseException) -> Path | None:
    """Persist full startup/runtime traceback to %LOCALAPPDATA%\\ClipAtlasStudio\\crash.log."""
    try:
        log_dir = default_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "crash.log"
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        body = f"[{stamp}] Unhandled exception in ClipAtlas Studio\n{traceback.format_exc()}\n"
        log_path.write_text(body, encoding="utf-8", newline="\n")
        return log_path
    except Exception:
        return None


def run_gui_smoke_check(root_dir: Path, ui_dir: Path) -> int:
    """Launch real PyWebView Edge WebView2 main + overlay windows, verify load, and exit cleanly."""
    import webview

    icon_path = _resolve_icon_path(root_dir)
    smoke_storage_ctx = tempfile.TemporaryDirectory(prefix="clipatlas_guismoke_wv2_")
    webview_storage: Path | None = Path(smoke_storage_ctx.name)

    server = create_server(host="127.0.0.1", port=0, ui_dir=ui_dir)
    base_url = server.start_in_thread()
    _wait_for_health(base_url, timeout_s=12.0)

    bridge = DesktopBridge(base_url=base_url)
    main_window = webview.create_window(
        title=f"{MAIN_WINDOW_TITLE} (GUI Smoke)",
        url=f"{base_url}/",
        js_api=bridge,
        width=1100,
        height=768,
        min_size=(860, 620),
        background_color="#F8FAFD",
    )
    bridge.bind_main_window(main_window)

    result: dict[str, Any] = {"gui_smoke_check": "failed", "error": "did not run"}
    loaded_event = threading.Event()
    main_window.events.loaded += lambda: loaded_event.set()

    def _verify_and_close() -> None:
        try:
            if not loaded_event.wait(15.0):
                raise TimeoutError("Main WebView2 window did not fire loaded event within 15s")
            time.sleep(0.5)
            probe = main_window.evaluate_js(
                "({title: document.title, "
                "hasApi: Boolean(window.pywebview && window.pywebview.api), "
                "hasLiveBtn: Boolean(document.querySelector('[data-testid=\"live-toggle-btn\"]'))})"
            )
            if not isinstance(probe, dict) or not probe.get("hasLiveBtn"):
                raise RuntimeError(f"Main DOM probe failed: {probe!r}")

            ov_res = bridge.toggle_overlay(True)
            if not ov_res.get("visible"):
                raise RuntimeError(f"Overlay failed to open: {ov_res!r}")
            ov_win = bridge._overlay_window
            if ov_win is not None:
                ov_loaded = threading.Event()
                ov_win.events.loaded += lambda: ov_loaded.set()
                ov_loaded.wait(8.0)
            time.sleep(0.35)
            bridge.set_overlay_click_through(True)
            bridge.set_overlay_click_through(False)
            bridge.resize_overlay_preset(900, 3)
            bridge.toggle_overlay(False)
            time.sleep(0.15)

            result.clear()
            result.update(
                {
                    "gui_smoke_check": "ok",
                    "title": str(probe.get("title") or ""),
                    "has_pywebview_api": bool(probe.get("hasApi")),
                    "overlay_ok": True,
                    "renderer": str(getattr(webview, "renderer", "") or ""),
                }
            )
        except Exception as exc:
            result.clear()
            result.update(
                {
                    "gui_smoke_check": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        finally:
            bridge.mark_shutting_down()
            time.sleep(0.15)
            try:
                main_window.destroy()
            except Exception:
                pass

    start_kwargs: dict[str, Any] = {"debug": False}
    if icon_path is not None:
        start_kwargs["icon"] = str(icon_path)
    if webview_storage is not None:
        start_kwargs["private_mode"] = False
        start_kwargs["storage_path"] = str(webview_storage)

    try:
        if sys.platform == "win32":
            webview.start(_verify_and_close, gui="edgechromium", **start_kwargs)
        else:
            webview.start(_verify_and_close, **start_kwargs)
    except Exception as exc:
        _write_crash_log(exc)
        print(
            json.dumps(
                {"gui_smoke_check": "failed", "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    finally:
        bridge.mark_shutting_down()
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            smoke_storage_ctx.cleanup()
        except Exception:
            pass

    if result.get("gui_smoke_check") == "ok":
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
    return 1


def run_desktop_app(root_dir: Path, ui_dir: Path, port: int = 0, debug: bool = False) -> int:
    """Launch the native Windows 11 PyWebView desktop application."""
    import webview

    _set_win11_app_user_model_id()
    mutex = _SingleInstanceGuard()
    if not mutex.acquire():
        return 0

    icon_path = _resolve_icon_path(root_dir)
    webview_storage = default_data_dir() / "webview2"
    try:
        webview_storage.mkdir(parents=True, exist_ok=True)
    except Exception:
        webview_storage = None

    server = create_server(host="127.0.0.1", port=port, ui_dir=ui_dir)
    base_url = server.start_in_thread()
    _wait_for_health(base_url, timeout_s=12.0)

    bridge = DesktopBridge(base_url=base_url)
    hotkeys = GlobalHotkeyManager(
        callbacks={
            HOTKEY_TOGGLE_OVERLAY: lambda: bridge.toggle_overlay(None),
            HOTKEY_TOGGLE_LOCK: lambda: bridge.set_overlay_click_through(None),
            HOTKEY_TOGGLE_LIVE: lambda: bridge.toggle_live_from_hotkey(),
            HOTKEY_HISTORY_PREV: lambda: bridge.scrub_overlay_history("prev"),
            HOTKEY_HISTORY_NEXT: lambda: bridge.scrub_overlay_history("next"),
        }
    )
    bridge.bind_hotkeys(hotkeys)
    hotkeys.start()

    main_window = webview.create_window(
        title=MAIN_WINDOW_TITLE,
        url=f"{base_url}/",
        js_api=bridge,
        width=1100,
        height=768,
        min_size=(860, 620),
        background_color="#F8FAFD",
    )
    bridge.bind_main_window(main_window)

    def _on_main_closed() -> None:
        bridge.mark_shutting_down()
        threading.Thread(target=server.shutdown, name="clipatlas-shutdown", daemon=True).start()

    main_window.events.closed += _on_main_closed

    start_kwargs: dict[str, Any] = {"debug": debug}
    if icon_path is not None:
        start_kwargs["icon"] = str(icon_path)
    if webview_storage is not None:
        start_kwargs["private_mode"] = False
        start_kwargs["storage_path"] = str(webview_storage)

    try:
        if sys.platform == "win32":
            webview.start(gui="edgechromium", **start_kwargs)
        else:
            webview.start(**start_kwargs)
    finally:
        bridge.mark_shutting_down()
        try:
            server.shutdown()
        except Exception:
            pass
        mutex.release()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClipAtlas Studio Desktop")
    parser.add_argument(
        "--smoke-check",
        action="store_true",
        help="Start local backend server, verify /api/health returns 200, and exit.",
    )
    parser.add_argument(
        "--gui-smoke-check",
        action="store_true",
        help="Launch real Edge WebView2 main + overlay windows, verify DOM/bridge load, and exit.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port for local backend server (default: 0 = ephemeral).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable WebView DevTools for debugging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    root_dir = _resolve_resource_root()
    _bootstrap_bundled_binaries(root_dir)
    ui_dir = root_dir / "ui"
    args = parse_args(argv)

    if args.smoke_check:
        return run_smoke_check(ui_dir=ui_dir)
    if args.gui_smoke_check:
        return run_gui_smoke_check(root_dir=root_dir, ui_dir=ui_dir)
    try:
        return run_desktop_app(root_dir=root_dir, ui_dir=ui_dir, port=args.port, debug=args.debug)
    except Exception as exc:
        _write_crash_log(exc)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
