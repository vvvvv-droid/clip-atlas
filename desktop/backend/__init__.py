"""ClipAtlas Studio desktop backend package."""

from __future__ import annotations

import ctypes
import importlib.util
import os
import shutil
import site
import sys
import threading
import types
from pathlib import Path
from typing import Any

__version__ = "0.3.0"

APP_DIR_NAME = "ClipAtlasStudio"
REQUIRED_CUDA_DLLS: tuple[str, ...] = ("cublas64_12.dll", "cublasLt64_12.dll")
CUDA_PENDING_REMOVE_MARKER = ".pending_remove"
DEFAULT_DEMO_CANDIDATES: tuple[Path, ...] = (
    Path(r"E:\chanwu\03_视频与多媒体工具\clip-atlas-demo\3b1b_llm_briefly.mp4"),
)

_DLL_LOCK = threading.Lock()
_DLL_DIR_HANDLES: list[Any] = []
_REGISTERED_DLL_DIRS: set[Path] = set()
_AV_SHIM_ATTR = "_clip_atlas_av_shim"


def app_root_dir() -> Path:
    """Return the application root directory (works in dev and PyInstaller --onedir)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def resolve_ui_dir(override: Path | None = None) -> Path:
    """Locate the static Material 3 UI directory."""
    if override is not None:
        return Path(override).resolve()
    candidates = [
        app_root_dir() / "ui",
        Path(sys.executable).resolve().parent / "ui",
        Path(__file__).resolve().parent.parent / "ui",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[-1]


def default_data_dir(override: Path | None = None) -> Path:
    """Return writable per-user data directory for settings, runtime packs, and model cache."""
    if override is not None:
        path = Path(override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    env_override = os.environ.get("CLIP_ATLAS_STUDIO_DATA_DIR", "").strip()
    if env_override:
        path = Path(env_override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    path = base / APP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_output_dir(override: Path | None = None) -> Path:
    """Return default writable output directory for generated HTML atlases."""
    if override is not None:
        path = Path(override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    env_override = os.environ.get("CLIP_ATLAS_STUDIO_OUTPUT_DIR", "").strip()
    if env_override:
        path = Path(env_override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    docs = Path.home() / "Documents"
    base = docs if docs.is_dir() else Path.home()
    path = base / APP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def cuda_runtime_dir(data_dir: Path | None = None) -> Path:
    """Return the per-user drop-in directory for on-demand CUDA 12 cuBLAS DLLs."""
    return default_data_dir(data_dir) / "cuda_runtime"


def cleanup_deferred_cuda_runtime(data_dir: Path | None = None) -> bool:
    """Execute deferred CUDA DLL cleanup scheduled by a prior session before DLLs load."""
    try:
        rt_dir = cuda_runtime_dir(data_dir)
    except Exception:
        return False
    marker = rt_dir / CUDA_PENDING_REMOVE_MARKER
    if not marker.is_file():
        return False
    all_removed = True
    for filename in (*REQUIRED_CUDA_DLLS, "nvblas64_12.dll"):
        target = rt_dir / filename
        if target.is_file():
            try:
                target.unlink()
            except OSError:
                all_removed = False
    if all_removed:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
    return all_removed


def ensure_faster_whisper_av_guard() -> bool:
    """Ensure ``faster_whisper`` imports cleanly even when PyAV (``av``) is excluded.

    ``faster_whisper`` imports ``av`` unconditionally at top level in ``faster_whisper/audio.py``
    for file decoding, even though our streaming pipeline feeds 16 kHz ``np.ndarray`` buffers
    directly. In ultra-slim builds where ``av`` (~79 MB) is omitted, this installs a tiny
    lazy-error stub in ``sys.modules['av']`` so ``WhisperModel`` and Silero VAD load cleanly.

    Returns True if real PyAV is available, False if the lightweight stub is active.
    """
    existing = sys.modules.get("av")
    if existing is not None:
        return not bool(getattr(existing, _AV_SHIM_ATTR, False))
    try:
        if importlib.util.find_spec("av") is not None:
            return True
    except (ImportError, ValueError, AttributeError):
        pass

    stub = types.ModuleType("av")
    setattr(stub, _AV_SHIM_ATTR, True)
    stub.__doc__ = "Lightweight stub installed when PyAV is intentionally omitted."

    def _missing_av_attr(attr: str) -> Any:
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        raise ImportError(
            "PyAV (av) is omitted in lightweight ClipAtlas Studio builds; "
            "pass numpy.ndarray directly or decode media via ffmpeg/wave."
        )

    stub.__getattr__ = _missing_av_attr  # type: ignore[method-assign]
    sys.modules["av"] = stub
    return False


def is_av_available() -> bool:
    """Return True if real PyAV (not our lightweight stub) is importable."""
    existing = sys.modules.get("av")
    if existing is not None:
        return not bool(getattr(existing, _AV_SHIM_ATTR, False))
    try:
        return importlib.util.find_spec("av") is not None
    except (ImportError, ValueError, AttributeError):
        return False


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _ProcessMemoryCountersEx2(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
        ("PrivateWorkingSetSize", ctypes.c_size_t),
        ("SharedCommitUsage", ctypes.c_uint64),
    ]


def get_process_memory_rss_mb() -> float:
    """Return truthful process RAM (Win11 Task Manager PrivateWorkingSetSize) in MB via ctypes."""
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            hproc = kernel32.GetCurrentProcess()

            fn = getattr(kernel32, "K32GetProcessMemoryInfo", None)
            if fn is None:
                psapi = ctypes.windll.psapi
                fn = psapi.GetProcessMemoryInfo
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
            fn.restype = ctypes.c_int

            # Prefer Win11 PROCESS_MEMORY_COUNTERS_EX2.PrivateWorkingSetSize (exact Task Manager
            # "Memory" column — excludes shared DLL images and CUDA virtual reservations).
            ex2 = _ProcessMemoryCountersEx2()
            ex2.cb = ctypes.sizeof(ex2)
            if fn(hproc, ctypes.byref(ex2), ex2.cb) and ex2.PrivateWorkingSetSize > 0:
                return round(float(ex2.PrivateWorkingSetSize) / (1024.0 * 1024.0), 1)

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            if fn(hproc, ctypes.byref(counters), counters.cb):
                return round(float(counters.WorkingSetSize) / (1024.0 * 1024.0), 1)
        except Exception:
            return 0.0
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KB, macOS reports bytes.
        divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
        return round(float(usage) / divisor, 1)
    except Exception:
        return 0.0


def trim_process_working_set() -> bool:
    """Return freed C/Win32 heap segments to the OS honestly (without artificial WS flushing)."""
    if os.name != "nt":
        return False
    compacted = False
    try:
        ucrt = ctypes.CDLL("ucrtbase")
        ucrt._heapmin.restype = ctypes.c_int
        if ucrt._heapmin() == 0:
            compacted = True
    except Exception:
        pass
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetProcessHeap.restype = ctypes.c_void_p
        heap = kernel32.GetProcessHeap()
        if heap:
            kernel32.HeapCompact.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.HeapCompact.restype = ctypes.c_size_t
            if kernel32.HeapCompact(heap, 0):
                compacted = True
    except Exception:
        pass
    return compacted


def resolve_binary(name: str) -> str | None:
    """Resolve an external binary (ffmpeg/ffprobe/yt-dlp) in frozen bundle, user tools, or PATH."""
    exe_names = [f"{name}.exe", name] if os.name == "nt" and not name.endswith(".exe") else [name]
    search_dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_dirs.append(Path(meipass))
    exe_dir = Path(sys.executable).resolve().parent
    search_dirs.extend([exe_dir, exe_dir / "_internal", app_root_dir()])

    # Per-user drop-in tools directory (%LOCALAPPDATA%\ClipAtlasStudio\tools\...)
    try:
        user_tools = default_data_dir() / "tools"
        search_dirs.extend([user_tools / "ffmpeg" / "bin", user_tools / "ffmpeg", user_tools])
    except Exception:
        pass

    for directory in search_dirs:
        for exe_name in exe_names:
            candidate = directory / exe_name
            if candidate.is_file():
                return str(candidate)

    found = shutil.which(name)
    if found:
        return found
    return shutil.which(name, path=str(exe_dir))


def find_demo_media() -> Path | None:
    """Locate the bundled/local 3Blue1Brown demo video if present on disk."""
    env_demo = os.environ.get("CLIP_ATLAS_DEMO_MEDIA", "").strip()
    if env_demo:
        candidate = Path(env_demo)
        if candidate.is_file():
            return candidate
    relative_demo = (
        Path(__file__).resolve().parent.parent.parent / "clip-atlas-demo" / "3b1b_llm_briefly.mp4"
    )
    for candidate in (relative_demo, *DEFAULT_DEMO_CANDIDATES):
        if candidate.is_file():
            return candidate
    return None


def _candidate_cuda_dll_dirs_with_source(data_dir: Path | None = None) -> list[tuple[Path, str]]:
    """Collect candidate directories containing CUDA 12 / cuBLAS / cuDNN / CTranslate2 DLLs
    tagged with their origin source (``bundle`` | ``user_runtime`` | ``venv`` | ``toolkit``).
    """
    tagged_roots: list[tuple[Path, str]] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        tagged_roots.append((Path(meipass), "bundle"))
    exe_dir = Path(sys.executable).resolve().parent
    if meipass or (exe_dir / "_internal").is_dir():
        tagged_roots.extend([(exe_dir, "bundle"), (exe_dir / "_internal", "bundle")])

    # Per-user drop-in CUDA runtime directory (%LOCALAPPDATA%\ClipAtlasStudio\cuda_runtime).
    try:
        rt_dir = cuda_runtime_dir(data_dir)
        if not (rt_dir / CUDA_PENDING_REMOVE_MARKER).is_file():
            tagged_roots.append((rt_dir, "user_runtime"))
    except Exception:
        pass

    # Active Python environment site-packages (dev / .venv).
    try:
        for sp in site.getsitepackages():
            tagged_roots.append((Path(sp), "venv"))
    except Exception:
        pass
    tagged_roots.append((Path(sys.prefix) / "Lib" / "site-packages", "venv"))

    for mod_name in ("ctranslate2", "nvidia.cublas", "nvidia.cuda_nvrtc", "nvidia.cuda_runtime"):
        try:
            spec = importlib.util.find_spec(mod_name)
            if spec is not None:
                if spec.submodule_search_locations:
                    for loc in spec.submodule_search_locations:
                        p = Path(loc)
                        tagged_roots.append((p, "venv"))
                        tagged_roots.append((p / "bin", "venv"))
                elif spec.origin:
                    tagged_roots.append((Path(spec.origin).parent, "venv"))
        except Exception:
            pass

    # Host CUDA Toolkit 12.x (newest first, preferring 12.9/12.8 for Blackwell sm_120).
    cuda_env = os.environ.get("CUDA_PATH", "").strip()
    if cuda_env:
        tagged_roots.append((Path(cuda_env) / "bin", "toolkit"))
    toolkit_base = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
    if toolkit_base.is_dir():
        v12_dirs = sorted(
            [p for p in toolkit_base.glob("v12.*") if p.is_dir()],
            key=lambda p: p.name,
            reverse=True,
        )
        for vdir in v12_dirs:
            tagged_roots.append((vdir / "bin", "toolkit"))

    subpaths = (
        Path("."),
        Path("ctranslate2"),
        Path("nvidia") / "cublas" / "bin",
        Path("nvidia") / "cuda_runtime" / "bin",
        Path("nvidia") / "cuda_nvrtc" / "bin",
        Path("nvidia") / "cudnn" / "bin",
    )
    candidates: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for root, source in tagged_roots:
        for sub in subpaths:
            try:
                folder = (root / sub).resolve()
            except OSError:
                continue
            if folder in seen or not folder.is_dir():
                continue
            seen.add(folder)
            if any(
                (folder / marker).is_file()
                for marker in (
                    "cublas64_12.dll",
                    "cublasLt64_12.dll",
                    "cudnn64_9.dll",
                    "cudart64_12.dll",
                    "ctranslate2.dll",
                )
            ):
                candidates.append((folder, source))
    return candidates


def _candidate_cuda_dll_dirs(data_dir: Path | None = None) -> list[Path]:
    return [folder for folder, _source in _candidate_cuda_dll_dirs_with_source(data_dir=data_dir)]


def inspect_cuda_runtime_status(data_dir: Path | None = None) -> dict[str, Any]:
    """Inspect per-user CUDA runtime pack disk usage and highest-priority cuBLAS DLL origin."""
    rt_dir = cuda_runtime_dir(data_dir)
    pending_remove = (rt_dir / CUDA_PENDING_REMOVE_MARKER).is_file()
    user_has_all = (
        not pending_remove
        and rt_dir.is_dir()
        and all((rt_dir / dll).is_file() for dll in REQUIRED_CUDA_DLLS)
    )

    total_bytes = 0
    if rt_dir.is_dir():
        for item in rt_dir.iterdir():
            if item.is_file() and item.suffix.lower() == ".dll":
                try:
                    total_bytes += item.stat().st_size
                except OSError:
                    pass
    rt_mb = round(total_bytes / (1024.0 * 1024.0), 1)

    source = "none"
    for folder, origin in _candidate_cuda_dll_dirs_with_source(data_dir=data_dir):
        if all((folder / dll).is_file() for dll in REQUIRED_CUDA_DLLS):
            source = origin
            break

    return {
        "cuda_runtime_dir": str(rt_dir),
        "cuda_runtime_installed": user_has_all,
        "cuda_runtime_mb": rt_mb,
        "cuda_runtime_source": source,
        "cuda_pending_remove": pending_remove,
    }


def register_cuda_dll_directories(data_dir: Path | None = None) -> list[Path]:
    """Register CUDA/cuBLAS/cuDNN DLL directories for frozen builds, user runtime, .venv, and host CUDA.

    Uses both ``os.add_dll_directory`` (retaining directory handles for process lifetime)
    and ``PATH`` prepending so native ``LoadLibrary`` calls inside ``ctranslate2.dll``
    reliably find ``cublas64_12.dll`` and ``cublasLt64_12.dll``.
    """
    if os.name != "nt":
        return []

    with _DLL_LOCK:
        cleanup_deferred_cuda_runtime(data_dir=data_dir)
        candidates = _candidate_cuda_dll_dirs(data_dir=data_dir)
        add_dll_dir = getattr(os, "add_dll_directory", None)
        current_path = os.environ.get("PATH", "")
        current_entries = {p.lower() for p in current_path.split(os.pathsep) if p}
        prepend: list[str] = []

        for folder in candidates:
            if folder not in _REGISTERED_DLL_DIRS:
                if add_dll_dir is not None:
                    try:
                        handle = add_dll_dir(str(folder))
                        _DLL_DIR_HANDLES.append(handle)
                    except OSError:
                        pass
                _REGISTERED_DLL_DIRS.add(folder)
            folder_str = str(folder)
            if folder_str.lower() not in current_entries:
                prepend.append(folder_str)
                current_entries.add(folder_str.lower())

        if prepend:
            os.environ["PATH"] = os.pathsep.join(prepend) + os.pathsep + current_path

        return sorted(_REGISTERED_DLL_DIRS)


__all__ = [
    "APP_DIR_NAME",
    "CUDA_PENDING_REMOVE_MARKER",
    "REQUIRED_CUDA_DLLS",
    "__version__",
    "app_root_dir",
    "cleanup_deferred_cuda_runtime",
    "cuda_runtime_dir",
    "default_data_dir",
    "default_output_dir",
    "ensure_faster_whisper_av_guard",
    "find_demo_media",
    "get_process_memory_rss_mb",
    "inspect_cuda_runtime_status",
    "is_av_available",
    "register_cuda_dll_directories",
    "resolve_binary",
    "resolve_ui_dir",
    "trim_process_working_set",
]
