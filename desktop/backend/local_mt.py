"""Local AI server auto-discovery (<300ms) & opt-in managed Vulkan llama-server + HY-MT1.5-1.8B runtime.

Keeps ClipAtlas Studio's base Windows installer ultra-slim (stdlib-only HTTP, zero bundled GGUF
or llama-cpp-python wheels) while enabling:
1. Sub-300ms parallel discovery of running local Ollama (11434), LM Studio (1234), and
   llama-server (18181 / 8080) instances on loopback.
2. Optional 1-click download & managed launch of Vulkan `llama-server` (~30 MB ZIP) +
   Tencent `HY-MT1.5-1.8B-Q4_K_M.gguf` (~1.13 GB) in `%LOCALAPPDATA%\\ClipAtlasStudio\\local_mt\\`
   with HuggingFace + `hf-mirror.com` auto-fallback, atomic file swaps, idle VRAM auto-unload,
   and clean subprocess termination (zero zombie processes).
"""

from __future__ import annotations

import atexit
import concurrent.futures
import ctypes
import http.client
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import weakref
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import IO, Any

from clip_atlas.errors import InputError
from clip_atlas.sources.url_guard import validate_http_url

from backend import __version__, default_data_dir

logger = logging.getLogger(__name__)

HYMT_REPO_ID = "tencent/HY-MT1.5-1.8B-GGUF"
HYMT_FILENAME = "HY-MT1.5-1.8B-Q4_K_M.gguf"
HYMT_MODEL_ID = "HY-MT1.5-1.8B"
HYMT_MODEL_NAME = "Tencent HY-MT1.5-1.8B (Q4_K_M)"
HYMT_SIZE_GB = 1.13
HYMT_VRAM_GB = 1.8
DEFAULT_LOCAL_MT_PORT = 18181

LLAMA_CPP_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"
LLAMA_CPP_FALLBACK_VULKAN_URL = (
    "https://github.com/ggml-org/llama.cpp/releases/download/b13683/"
    "llama-b13683-bin-win-vulkan-x64.zip"
)
LLAMA_CPP_FALLBACK_CPU_URL = (
    "https://github.com/ggml-org/llama.cpp/releases/download/b13683/"
    "llama-b13683-bin-win-cpu-x64.zip"
)

HF_DIRECT_MODEL_URL = f"https://huggingface.co/{HYMT_REPO_ID}/resolve/main/{HYMT_FILENAME}"
HF_MIRROR_MODEL_URL = f"https://hf-mirror.com/{HYMT_REPO_ID}/resolve/main/{HYMT_FILENAME}"

_DOWNLOAD_CHUNK_BYTES = 262_144  # 256 KB
MAX_RELEASES_JSON_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_SERVER_ZIP_BYTES = 250 * 1024 * 1024  # 250 MB
MAX_MODEL_DOWNLOAD_BYTES = int(2.5 * 1024 * 1024 * 1024)  # 2.5 GB
MAX_EXTRACTED_SERVER_BYTES = 500 * 1024 * 1024  # 500 MB
_USER_AGENT = f"ClipAtlasStudio/{__version__}"
_SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def _validate_https_download_url(url: str) -> str:
    safe = validate_http_url(url)
    if urllib.parse.urlsplit(safe).scheme.lower() != "https":
        raise InputError(f"Only https:// download URLs are allowed, got: {safe!r}")
    return safe


def _exceeds_content_length(headers: Any, limit: int) -> bool:
    if headers is None or not hasattr(headers, "get"):
        return False
    declared = str(headers.get("Content-Length") or "").strip()
    if not (declared.isascii() and declared.isdigit()):
        return False
    stripped = declared.lstrip("0") or "0"
    return len(stripped) > len(str(limit)) or int(stripped) > limit


def _read_capped_bytes(resp: Any, limit: int, label: str) -> bytes:
    if _exceeds_content_length(getattr(resp, "headers", None), limit):
        raise ValueError(f"{label} declares Content-Length exceeding {limit} byte cap.")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(min(_DOWNLOAD_CHUNK_BYTES, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"{label} exceeds {limit} byte cap.")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_safe_zip_member(filename: str) -> bool:
    norm = filename.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return False
    return ".." not in PurePosixPath(norm).parts


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK((info.external_attr >> 16) & 0o170000)


def _weak_atexit_stop(ref: weakref.ReferenceType[LocalMTManager]) -> None:
    mgr = ref()
    if mgr is not None:
        try:
            mgr.stop()
        except Exception:
            pass


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects to non-https or private/loopback/SSRF targets."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        safe_url = _validate_https_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, safe_url)


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _attach_kill_on_close_job(proc: subprocess.Popen[bytes]) -> int | None:
    """Attach a Win32 KILL_ON_JOB_CLOSE job object so forced parent death reaps llama-server."""
    if os.name != "nt":
        return None
    job: int | None = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        job_ptr = kernel32.CreateJobObjectW(None, None)
        if not job_ptr:
            return None
        job = int(job_ptr)
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            ctypes.c_void_p(job),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        proc_handle = getattr(proc, "_handle", None)
        if not ok_set or not proc_handle:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        ok_assign = kernel32.AssignProcessToJobObject(
            ctypes.c_void_p(job), ctypes.c_void_p(int(proc_handle))
        )
        if not ok_assign:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return job
    except Exception as exc:
        logger.debug("Win32 job object attach skipped: %s", exc)
        if job:
            _close_job_handle(job)
        return None


def _close_job_handle(handle: int | None) -> None:
    if not handle or os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


_PREFERRED_MODEL_TOKENS: tuple[str, ...] = (
    "hy-mt",
    "hunyuan-mt",
    "qwen3",
    "qwen2.5",
    "qwen",
    "translategemma",
    "deepseek",
    "gemma",
    "llama",
)


def _pick_recommended_model(models: list[str], fallback: str = "") -> str:
    if not models:
        return fallback
    for token in _PREFERRED_MODEL_TOKENS:
        for name in models:
            if token in name.lower():
                return name
    return models[0]


def _probe_single_local_server(
    kind: str,
    label: str,
    port: int,
    path: str,
    base_url: str,
    mode: str,
    timeout_s: float,
) -> dict[str, Any] | None:
    """Direct loopback HTTP probe bypassing OS/VPN proxies so latency stays <250ms."""
    started = time.monotonic()
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
        conn.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        raw = _read_capped_bytes(resp, MAX_RELEASES_JSON_BYTES, "local server models JSON")
        if resp.status >= 400:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        models: list[str] = []
        if kind == "ollama" and isinstance(payload, dict):
            for entry in payload.get("models") or []:
                if isinstance(entry, dict):
                    name = str(entry.get("name") or entry.get("model") or "").strip()
                    if name:
                        models.append(name)
        elif isinstance(payload, dict):
            for entry in payload.get("data") or []:
                if isinstance(entry, dict):
                    mid = str(entry.get("id") or "").strip()
                    if mid:
                        models.append(mid)
            if not models and isinstance(payload.get("models"), list):
                for entry in payload["models"]:
                    if isinstance(entry, dict):
                        mid = str(entry.get("name") or entry.get("model") or "").strip()
                        if mid:
                            models.append(mid)
        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        return {
            "kind": kind,
            "label": label,
            "base_url": base_url,
            "mode": mode,
            "models": models,
            "recommended_model": _pick_recommended_model(
                models, "qwen3:4b" if kind == "ollama" else HYMT_MODEL_ID
            ),
            "latency_ms": elapsed_ms,
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def detect_local_servers(
    *,
    timeout_s: float = 0.24,
    local_mt_manager: LocalMTManager | None = None,
) -> dict[str, Any]:
    """Probe Ollama (11434), LM Studio (1234), and llama-server (18181/8080) in parallel (<300ms)."""
    clamped_timeout = max(0.05, min(0.28, float(timeout_s)))
    targets = (
        ("ollama", "本地 Ollama", 11434, "/api/tags", "http://127.0.0.1:11434", "ollama"),
        ("lmstudio", "LM Studio", 1234, "/v1/models", "http://127.0.0.1:1234/v1", "openai"),
        (
            "llama_server",
            "本地 llama-server (18181)",
            DEFAULT_LOCAL_MT_PORT,
            "/v1/models",
            f"http://127.0.0.1:{DEFAULT_LOCAL_MT_PORT}/v1",
            "openai",
        ),
        (
            "llama_server",
            "本地 llama-server (8080)",
            8080,
            "/v1/models",
            "http://127.0.0.1:8080/v1",
            "openai",
        ),
    )

    servers: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(targets), thread_name_prefix="local-probe"
    ) as pool:
        futs = [pool.submit(_probe_single_local_server, *spec, clamped_timeout) for spec in targets]
        done, _ = concurrent.futures.wait(futs, timeout=clamped_timeout + 0.06)
        for fut in futs:
            if fut in done:
                try:
                    res = fut.result(timeout=0.01)
                    if res is not None:
                        servers.append(res)
                except Exception:
                    pass

    managed = (
        local_mt_manager.get_status()
        if local_mt_manager is not None
        else LocalMTManager().get_status()
    )
    return {
        "ok": True,
        "servers": servers,
        "managed_local_mt": managed,
    }


def _detect_vulkan_backend() -> str:
    """Return 'vulkan' on x64 Windows (supports NVIDIA/AMD/Intel) or 'cpu' fallback."""
    if os.name == "nt":
        sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        if (sys32 / "vulkan-1.dll").is_file():
            return "vulkan"
    return "cpu"


class LocalMTManager:
    """Manages opt-in download, lifecycle, and idle VRAM unloading of local HY-MT1.5-1.8B."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        broadcaster: Any | None = None,
        port: int = DEFAULT_LOCAL_MT_PORT,
        idle_unload_s: int = 300,
        url_opener: Callable[[urllib.request.Request, float], Any] | None = None,
    ) -> None:
        self.data_dir = default_data_dir(data_dir)
        self.root_dir = self.data_dir / "local_mt"
        self.server_dir = self.root_dir / "server"
        self.models_dir = self.root_dir / "models"
        self.port = int(port)
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.broadcaster = broadcaster
        self._url_opener = url_opener
        self._idle_unload_s = max(0, int(idle_unload_s))
        self._gpu_backend = _detect_vulkan_backend()

        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._job_handle: int | None = None
        self._downloading = False
        self._progress = 0.0
        self._stage = "idle"
        self._message = ""
        self._error = ""
        self._thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._atexit_registered = False

    @property
    def server_exe(self) -> Path:
        exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
        return self.server_dir / exe_name

    @property
    def model_path(self) -> Path:
        return self.models_dir / HYMT_FILENAME

    def is_installed(self) -> bool:
        return (
            self.server_exe.is_file()
            and self.model_path.is_file()
            and self.model_path.stat().st_size > 1024
        )

    def is_running(self) -> bool:
        job_to_close: int | None = None
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                return True
            if proc is not None and proc.poll() is not None:
                self._proc = None
                job_to_close = self._job_handle
                self._job_handle = None
                self._cancel_idle_timer_locked()
        if job_to_close:
            _close_job_handle(job_to_close)
        return False

    def set_idle_unload_s(self, seconds: int) -> None:
        with self._lock:
            self._idle_unload_s = max(0, int(seconds))
            if self.is_running():
                self._arm_idle_timer_locked()

    def touch_activity(self) -> None:
        with self._lock:
            if self.is_running():
                self._arm_idle_timer_locked()

    def _cancel_idle_timer_locked(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self._idle_unload_s <= 0:
            return
        timer = threading.Timer(float(self._idle_unload_s), self._on_idle_timeout)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timeout(self) -> None:
        logger.info("Local HY-MT1.5 idle timeout reached; stopping llama-server to free VRAM.")
        self.stop()

    def _atexit_cleanup(self) -> None:
        try:
            self.stop()
        except Exception:
            pass

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            running = self.is_running()
            installed = self.is_installed()
            downloading = self._downloading
            progress = round(float(self._progress), 3)
            stage = self._stage
            if not downloading:
                if running:
                    stage = "running"
                    progress = 1.0
                elif installed and stage not in ("error", "stopped"):
                    stage = "installed"
                    progress = 1.0
            error = self._error

        return {
            "installed": installed,
            "running": running,
            "downloading": downloading,
            "progress": progress,
            "stage": stage,
            "base_url": self.base_url,
            "model_id": HYMT_MODEL_ID,
            "model_name": HYMT_MODEL_NAME,
            "size_gb": HYMT_SIZE_GB,
            "vram_gb": HYMT_VRAM_GB,
            "gpu_backend": self._gpu_backend,
            "error": error,
        }

    def _publish_progress(
        self,
        *,
        stage: str,
        progress: float,
        message: str,
        error: str = "",
    ) -> None:
        clamped = max(0.0, min(1.0, float(progress)))
        pct = int(round(clamped * 100.0))
        with self._lock:
            self._stage = stage
            self._progress = clamped
            self._message = message
            self._error = error

        status = self.get_status()
        evt = {
            "type": "runtime_progress",
            "task": "local_mt",
            "target": "local_mt",
            "stage": stage,
            "percent": pct,
            "progress": round(clamped, 3),
            "message": message,
            "installed": status["installed"],
            "running": status["running"],
            "error": error,
            "status": status,
        }
        if self.broadcaster is not None:
            try:
                self.broadcaster.publish(evt)
            except Exception as exc:
                logger.debug("local_mt runtime_progress broadcast error: %s", exc)

    def _open_url(self, url: str, timeout: float = 30.0) -> Any:
        safe_url = _validate_https_download_url(url)
        req = urllib.request.Request(safe_url, headers={"User-Agent": _USER_AGENT}, method="GET")
        if self._url_opener is not None:
            return self._url_opener(req, timeout)
        proxies = urllib.request.getproxies()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxies),
            _SafeHttpsRedirectHandler(),
        )
        resp = opener.open(req, timeout=timeout)
        try:
            final_url = str(resp.geturl()) if hasattr(resp, "geturl") else safe_url
            _validate_https_download_url(final_url)
        except Exception:
            try:
                resp.close()
            except Exception:
                pass
            raise
        return resp

    def _resolve_llama_server_url(self) -> str:
        prefer_vulkan = self._gpu_backend == "vulkan"
        try:
            with self._open_url(LLAMA_CPP_RELEASES_API, timeout=12.0) as resp:
                raw = _read_capped_bytes(resp, MAX_RELEASES_JSON_BYTES, "llama.cpp releases JSON")
                releases = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(releases, list):
                for rel in releases:
                    assets = rel.get("assets") if isinstance(rel, dict) else None
                    if not isinstance(assets, list):
                        continue
                    vulkan_url = ""
                    cpu_url = ""
                    for asset in assets:
                        if not isinstance(asset, dict):
                            continue
                        name = str(asset.get("name") or "").lower()
                        url = str(asset.get("browser_download_url") or "").strip()
                        if not url or not name.endswith(".zip"):
                            continue
                        if "win-vulkan-x64" in name:
                            vulkan_url = url
                        elif "win-cpu-x64" in name:
                            cpu_url = url
                    if prefer_vulkan and vulkan_url:
                        return vulkan_url
                    if cpu_url:
                        return cpu_url
        except Exception as exc:
            logger.debug("llama.cpp GitHub release lookup failed, using pinned fallback: %s", exc)
        return LLAMA_CPP_FALLBACK_VULKAN_URL if prefer_vulkan else LLAMA_CPP_FALLBACK_CPU_URL

    def _download_file(
        self,
        url: str,
        dst_path: Path,
        *,
        pct_start: float,
        pct_end: float,
        label: str,
        timeout: float = 120.0,
        max_bytes: int = MAX_MODEL_DOWNLOAD_BYTES,
    ) -> None:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst_path.with_suffix(dst_path.suffix + ".tmp")
        downloaded = 0
        total = 0
        last_pct = pct_start
        try:
            with self._open_url(url, timeout=timeout) as resp, tmp_path.open("wb") as fh:
                if _exceeds_content_length(getattr(resp, "headers", None), max_bytes):
                    raise ValueError(
                        f"{label} declares Content-Length exceeding {max_bytes} byte cap."
                    )
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except (AttributeError, TypeError, ValueError):
                    total = 0
                while True:
                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError(f"{label} download exceeded {max_bytes} byte cap.")
                    fh.write(chunk)
                    if total > 0:
                        frac = min(1.0, downloaded / float(total))
                        cur_pct = pct_start + (pct_end - pct_start) * frac
                        if cur_pct >= last_pct + 0.02 or frac >= 1.0:
                            last_pct = cur_pct
                            dl_mb = downloaded / (1024.0 * 1024.0)
                            tot_mb = total / (1024.0 * 1024.0)
                            self._publish_progress(
                                stage="downloading",
                                progress=cur_pct,
                                message=f"正在下载 {label} {dl_mb:.1f} / {tot_mb:.1f} MB...",
                            )
            if downloaded == 0:
                raise RuntimeError(f"{label} 下载结果为空。")
            os.replace(tmp_path, dst_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _extract_server_zip(self, zip_path: Path) -> None:
        self.server_dir.mkdir(parents=True, exist_ok=True)
        server_root = self.server_dir.resolve()
        found_exe = False
        total_extracted = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if not _is_safe_zip_member(info.filename):
                    raise RuntimeError(f"llama.cpp 压缩包包含不安全路径条目：{info.filename}")
                if _is_zip_symlink(info):
                    raise RuntimeError(f"llama.cpp 压缩包包含不安全符号链接条目：{info.filename}")
                if info.is_dir():
                    continue
                fname = Path(info.filename).name
                low = fname.lower()
                if not (low == "llama-server.exe" or low == "llama-server" or low.endswith(".dll")):
                    continue
                if info.file_size > MAX_EXTRACTED_SERVER_BYTES:
                    raise RuntimeError("llama.cpp 压缩包解压体积超出安全上限，已中止。")
                dst = (self.server_dir / fname).resolve()
                if dst.parent != server_root:
                    raise RuntimeError(f"不安全的目标路径：{fname}")
                tmp = self.server_dir / f".{fname}.tmp"
                try:
                    with zf.open(info, "r") as src_fh, tmp.open("wb") as out_fh:
                        while True:
                            chunk = src_fh.read(_DOWNLOAD_CHUNK_BYTES)
                            if not chunk:
                                break
                            total_extracted += len(chunk)
                            if total_extracted > MAX_EXTRACTED_SERVER_BYTES:
                                raise RuntimeError(
                                    "llama.cpp 压缩包解压总体积超出安全上限，已中止。"
                                )
                            out_fh.write(chunk)
                    os.replace(tmp, dst)
                except Exception:
                    tmp.unlink(missing_ok=True)
                    raise
                if low in ("llama-server.exe", "llama-server"):
                    found_exe = True
        if not found_exe:
            raise RuntimeError("解压 llama.cpp 压缩包后未找到 llama-server 可执行文件。")

    def _spawn_and_wait(self, *, gpu_layers: int) -> tuple[bool, str]:
        cmd = [
            str(self.server_exe),
            "-m",
            str(self.model_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--ctx-size",
            "2048",
            "--n-gpu-layers",
            str(gpu_layers),
            "--jinja",
            "--alias",
            HYMT_MODEL_ID,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.server_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_SUBPROCESS_NO_WINDOW,
        )
        job_handle = _attach_kill_on_close_job(proc)
        with self._lock:
            old_job = self._job_handle
            self._proc = proc
            self._job_handle = job_handle
            if not self._atexit_registered:
                self._atexit_registered = True
                atexit.register(_weak_atexit_stop, weakref.ref(self))
        if old_job:
            _close_job_handle(old_job)

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return False, f"llama-server 启动失败（退出码 {proc.returncode}）。"
            probe = _probe_single_local_server(
                "llama_server",
                "managed",
                self.port,
                "/v1/models",
                self.base_url,
                "openai",
                0.4,
            )
            if probe is not None:
                if proc.poll() is not None:
                    return (
                        False,
                        f"llama-server 启动失败（端口 {self.port} 可能已被占用，退出码 {proc.returncode}）。",
                    )
                return True, ""
            time.sleep(0.25)

        return False, "llama-server 启动超时（未在 20 秒内响应 /v1/models）。"

    def _terminate_proc_only(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            job = self._job_handle
            self._job_handle = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
            except Exception as exc:
                logger.debug("Error terminating managed llama-server: %s", exc)
        _close_job_handle(job)

    def _launch_server(self) -> None:
        if self.is_running():
            return
        if not self.is_installed():
            raise RuntimeError("本地 HY-MT1.5 尚未安装完成。")

        self._publish_progress(
            stage="starting",
            progress=0.94,
            message="正在启动本地 HY-MT1.5 推理引擎...",
        )
        initial_layers = -1 if self._gpu_backend == "vulkan" else 0
        ok, err_msg = self._spawn_and_wait(gpu_layers=initial_layers)
        if not ok and initial_layers != 0:
            logger.warning(
                "Vulkan llama-server launch failed (%s); retrying with CPU (--n-gpu-layers 0).",
                err_msg,
            )
            self._terminate_proc_only()
            self._publish_progress(
                stage="starting",
                progress=0.96,
                message="Vulkan 加速启动失败，正在自动回退至 CPU 模式...",
            )
            ok, err_msg = self._spawn_and_wait(gpu_layers=0)
            if ok:
                self._gpu_backend = "cpu"

        if not ok:
            self._terminate_proc_only()
            raise RuntimeError(err_msg)

        with self._lock:
            self._arm_idle_timer_locked()

        self._publish_progress(
            stage="running",
            progress=1.0,
            message=f"本地 HY-MT1.5-1.8B 已就绪 ({self._gpu_backend.upper()} · {self.base_url})",
        )

    def _install_worker(
        self,
        *,
        hf_mirror: str = "auto",
        local_server_zip: Path | None = None,
        local_model_path: Path | None = None,
    ) -> None:
        tmp_zip: Path | None = None
        try:
            self.root_dir.mkdir(parents=True, exist_ok=True)

            if not self.server_exe.is_file():
                if local_server_zip is not None:
                    if not local_server_zip.is_file():
                        raise FileNotFoundError(
                            f"指定的本地 llama-server 压缩包不存在：{local_server_zip}"
                        )
                    self._publish_progress(
                        stage="extracting",
                        progress=0.10,
                        message="正在解压本地 llama-server 运行库...",
                    )
                    self._extract_server_zip(local_server_zip)
                else:
                    self._publish_progress(
                        stage="resolving",
                        progress=0.03,
                        message="正在解析 llama.cpp Vulkan 引擎下载地址...",
                    )
                    zip_url = self._resolve_llama_server_url()
                    tmp_zip = self.root_dir / "_llama_server.zip"
                    self._download_file(
                        zip_url,
                        tmp_zip,
                        pct_start=0.05,
                        pct_end=0.18,
                        label="llama-server Vulkan 引擎",
                        timeout=120.0,
                        max_bytes=MAX_SERVER_ZIP_BYTES,
                    )
                    self._publish_progress(
                        stage="extracting",
                        progress=0.20,
                        message="正在解压 llama-server Vulkan 运行库...",
                    )
                    self._extract_server_zip(tmp_zip)

            if not (self.model_path.is_file() and self.model_path.stat().st_size > 1024):
                if local_model_path is not None:
                    if not local_model_path.is_file():
                        raise FileNotFoundError(f"指定的本地模型文件不存在：{local_model_path}")
                    self.models_dir.mkdir(parents=True, exist_ok=True)
                    tmp_m = self.model_path.with_suffix(".gguf.tmp")
                    try:
                        with local_model_path.open("rb") as src_fh, tmp_m.open("wb") as dst_fh:
                            shutil.copyfileobj(src_fh, dst_fh, length=_DOWNLOAD_CHUNK_BYTES)
                        os.replace(tmp_m, self.model_path)
                    except Exception:
                        try:
                            tmp_m.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                else:
                    if hf_mirror == "on":
                        urls = (HF_MIRROR_MODEL_URL, HF_DIRECT_MODEL_URL)
                    elif hf_mirror == "off":
                        urls = (HF_DIRECT_MODEL_URL,)
                    else:
                        urls = (HF_DIRECT_MODEL_URL, HF_MIRROR_MODEL_URL)

                    last_exc: Exception | None = None
                    for idx, url in enumerate(urls):
                        try:
                            source_note = "国内镜像" if "hf-mirror" in url else "HuggingFace"
                            self._publish_progress(
                                stage="downloading",
                                progress=0.22,
                                message=f"正在从 {source_note} 下载 HY-MT1.5-1.8B (Q4_K_M, ~1.13 GB)...",
                            )
                            self._download_file(
                                url,
                                self.model_path,
                                pct_start=0.22,
                                pct_end=0.92,
                                label=f"HY-MT1.5-1.8B ({source_note})",
                                timeout=300.0,
                                max_bytes=MAX_MODEL_DOWNLOAD_BYTES,
                            )
                            last_exc = None
                            break
                        except Exception as exc:
                            last_exc = exc
                            logger.warning(
                                "HY-MT1.5 download attempt %d (%s) failed: %s", idx + 1, url, exc
                            )
                    if last_exc is not None:
                        raise RuntimeError(f"HY-MT1.5 模型下载失败：{last_exc}") from last_exc

            self._launch_server()
        except Exception as exc:
            logger.warning("LocalMTManager install/start failed: %s", exc)
            self._publish_progress(
                stage="error",
                progress=0.0,
                message=f"本地 HY-MT1.5 部署失败：{exc}",
                error=str(exc),
            )
        finally:
            if tmp_zip is not None:
                try:
                    tmp_zip.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                self._downloading = False

    def start_install(
        self,
        *,
        hf_mirror: str = "auto",
        local_server_zip: str | None = None,
        local_model_path: str | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Start background (or sync for tests) install + launch of Vulkan llama-server + HY-MT1.5."""
        zip_p = Path(local_server_zip) if local_server_zip else None
        mod_p = Path(local_model_path) if local_model_path else None
        if zip_p is not None and not zip_p.is_file():
            raise FileNotFoundError(f"指定的本地 llama-server 压缩包不存在：{zip_p}")
        if mod_p is not None and not mod_p.is_file():
            raise FileNotFoundError(f"指定的本地模型文件不存在：{mod_p}")

        with self._lock:
            if self.is_running():
                return {"ok": True, "started": False, "status": self.get_status()}
            if self._downloading:
                return {"ok": True, "started": False, "status": self.get_status()}
            self._downloading = True
            self._error = ""
            self._stage = "starting" if self.is_installed() else "resolving"
            self._progress = 0.90 if self.is_installed() else 0.02

        if sync:
            self._install_worker(
                hf_mirror=hf_mirror,
                local_server_zip=zip_p,
                local_model_path=mod_p,
            )
            st = self.get_status()
            return {"ok": st["running"] or st["stage"] == "running", "started": True, "status": st}

        thread = threading.Thread(
            target=self._install_worker,
            kwargs={
                "hf_mirror": hf_mirror,
                "local_server_zip": zip_p,
                "local_model_path": mod_p,
            },
            name="local-mt-installer",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return {"ok": True, "started": True, "status": self.get_status()}

    def stop(self) -> dict[str, Any]:
        """Cleanly terminate the managed llama-server subprocess and reclaim VRAM."""
        with self._lock:
            self._cancel_idle_timer_locked()
        self._terminate_proc_only()

        with self._lock:
            is_downloading = self._downloading
            installed = self.is_installed()
            if not is_downloading:
                self._stage = "stopped" if installed else "idle"
                self._progress = 1.0 if installed else 0.0

        if not is_downloading:
            self._publish_progress(
                stage="stopped" if installed else "idle",
                progress=1.0 if installed else 0.0,
                message="已停止本地 HY-MT1.5 引擎并释放显存",
            )
        return {"ok": True, "status": self.get_status()}


__all__ = [
    "DEFAULT_LOCAL_MT_PORT",
    "HYMT_FILENAME",
    "HYMT_MODEL_ID",
    "HYMT_MODEL_NAME",
    "HYMT_REPO_ID",
    "HYMT_SIZE_GB",
    "HYMT_VRAM_GB",
    "LocalMTManager",
    "detect_local_servers",
]
