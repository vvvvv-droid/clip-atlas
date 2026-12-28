"""On-demand RTX CUDA 12 cuBLAS runtime installer & memory/runtime telemetry manager.

Keeps the base Windows installer ultra-slim (<95 MB) by omitting 735 MB of NVIDIA DLLs,
while letting RTX GPU owners 1-click install ONLY ``cublas64_12.dll`` + ``cublasLt64_12.dll``
from the official PyPI ``nvidia-cublas-cu12==12.9.2.10`` wheel into
``%LOCALAPPDATA%\\ClipAtlasStudio\\cuda_runtime\\`` and hot-enabling CUDA without restart.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import stat
import threading
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import IO, Any

from clip_atlas.errors import InputError
from clip_atlas.sources.url_guard import validate_http_url

from backend import (
    CUDA_PENDING_REMOVE_MARKER,
    REQUIRED_CUDA_DLLS,
    __version__,
    cuda_runtime_dir,
    default_data_dir,
    get_process_memory_rss_mb,
    inspect_cuda_runtime_status,
    is_av_available,
    register_cuda_dll_directories,
    resolve_binary,
)
from backend.asr_engine import detect_gpu_info

logger = logging.getLogger(__name__)

CUBLAS_PACKAGE = "nvidia-cublas-cu12"
CUBLAS_VERSION = "12.9.2.10"
PYPI_JSON_ENDPOINTS: tuple[str, ...] = (
    f"https://pypi.org/pypi/{CUBLAS_PACKAGE}/{CUBLAS_VERSION}/json",
    f"https://mirrors.aliyun.com/pypi/pypi/{CUBLAS_PACKAGE}/{CUBLAS_VERSION}/json",
)
_DOWNLOAD_CHUNK_BYTES = 262_144  # 256 KB
MAX_PYPI_JSON_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_WHEEL_DOWNLOAD_BYTES = 512 * 1024 * 1024  # 512 MB (real nvidia-cublas-cu12 whl ~340 MB)
MAX_EXTRACTED_DLL_BYTES = 900 * 1024 * 1024  # 900 MB (real cublas64_12 + cublasLt64_12 ~735 MB)
_USER_AGENT = f"ClipAtlasStudio/{__version__}"


def _validate_https_download_url(url: str) -> str:
    """Validate that a remote download URL is a public HTTPS URL (blocks file://, http://, SSRF)."""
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
    parts = PurePosixPath(norm).parts
    return ".." not in parts


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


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


class CudaRuntimeManager:
    """Manages on-demand install/removal of cuBLAS 12 DLLs and runtime status telemetry."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        broadcaster: Any | None = None,
        url_opener: Callable[[urllib.request.Request, float], Any] | None = None,
    ) -> None:
        self.data_dir = default_data_dir(data_dir)
        self.runtime_dir = cuda_runtime_dir(self.data_dir)
        self.broadcaster = broadcaster
        self._url_opener = url_opener
        self._lock = threading.Lock()
        self._installing = False
        self._stage = "idle"
        self._percent = 0
        self._message = ""
        self._thread: threading.Thread | None = None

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
        final_url = str(resp.geturl()) if hasattr(resp, "geturl") else safe_url
        _validate_https_download_url(final_url)
        return resp

    def _publish_progress(
        self,
        *,
        stage: str,
        percent: int,
        message: str,
        cuda_ready: bool | None = None,
        cuda_runtime_mb: float | None = None,
    ) -> None:
        pct = max(0, min(100, int(percent)))
        with self._lock:
            self._stage = stage
            self._percent = pct
            self._message = message

        rt = inspect_cuda_runtime_status(data_dir=self.data_dir)
        gpu = detect_gpu_info()
        evt = {
            "type": "runtime_progress",
            "task": "cuda",
            "stage": stage,
            "percent": pct,
            "message": message,
            "cuda_ready": gpu.cuda_ready if cuda_ready is None else bool(cuda_ready),
            "cuda_runtime_installed": rt["cuda_runtime_installed"],
            "cuda_runtime_mb": rt["cuda_runtime_mb"]
            if cuda_runtime_mb is None
            else round(float(cuda_runtime_mb), 1),
            "cuda_runtime_source": rt["cuda_runtime_source"],
        }
        if self.broadcaster is not None:
            try:
                self.broadcaster.publish(evt)
            except Exception as exc:
                logger.debug("runtime_progress broadcast error: %s", exc)

    def _resolve_wheel_url(self) -> tuple[str, str, int]:
        """Query PyPI JSON API for the official ``nvidia-cublas-cu12`` win_amd64 wheel URL."""
        last_exc: Exception | None = None
        for endpoint in PYPI_JSON_ENDPOINTS:
            try:
                with self._open_url(endpoint, timeout=15.0) as resp:
                    raw = _read_capped_bytes(resp, MAX_PYPI_JSON_BYTES, "PyPI JSON")
                payload = json.loads(raw.decode("utf-8", errors="replace"))
                urls = payload.get("urls") or []
                for entry in urls:
                    if not isinstance(entry, dict):
                        continue
                    fname = str(entry.get("filename") or "")
                    if fname.endswith(".whl") and "win_amd64" in fname.lower():
                        url = str(entry.get("url") or "").strip()
                        digests = entry.get("digests") or {}
                        sha256 = str(digests.get("sha256") or "").strip().lower()
                        size = int(entry.get("size") or 0)
                        if url:
                            return url, sha256, size
            except Exception as exc:
                last_exc = exc
                logger.warning("PyPI metadata lookup failed (%s): %s", endpoint, exc)
        raise RuntimeError(f"无法获取 CUDA 加速包下载地址：{last_exc or '未找到 win_amd64 wheel'}")

    def _extract_dlls_from_wheel(self, wheel_path: Path) -> list[Path]:
        """Extract ONLY ``cublas64_12.dll`` and ``cublasLt64_12.dll`` atomically."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        # Clear any deferred-removal marker since user explicitly wants CUDA installed now.
        (self.runtime_dir / CUDA_PENDING_REMOVE_MARKER).unlink(missing_ok=True)

        extracted: list[Path] = []
        wanted = {dll.lower(): dll for dll in REQUIRED_CUDA_DLLS}
        runtime_root = self.runtime_dir.resolve()
        total_extracted = 0
        with zipfile.ZipFile(wheel_path, "r") as zf:
            members: dict[str, zipfile.ZipInfo] = {}
            for info in zf.infolist():
                if not _is_safe_zip_member(info.filename):
                    raise RuntimeError(f"压缩包包含不安全路径条目：{info.filename}")
                if _is_zip_symlink(info):
                    raise RuntimeError(f"压缩包包含不安全符号链接条目：{info.filename}")
                members[Path(info.filename).name.lower()] = info
            missing = [orig for low, orig in wanted.items() if low not in members]
            if missing:
                raise RuntimeError(f"下载的加速包缺少必要运行库：{', '.join(missing)}")

            total_items = len(wanted)
            for idx, (low_name, canonical_name) in enumerate(wanted.items(), start=1):
                info = members[low_name]
                if info.file_size > MAX_EXTRACTED_DLL_BYTES:
                    raise RuntimeError("加速包解压体积超出安全上限，已中止。")
                dst = (self.runtime_dir / canonical_name).resolve()
                if dst.parent != runtime_root:
                    raise RuntimeError(f"不安全的目标路径：{canonical_name}")
                tmp = self.runtime_dir / f".{canonical_name}.tmp"
                try:
                    with zf.open(info, "r") as src_fh, tmp.open("wb") as out_fh:
                        while True:
                            chunk = src_fh.read(_DOWNLOAD_CHUNK_BYTES)
                            if not chunk:
                                break
                            total_extracted += len(chunk)
                            if total_extracted > MAX_EXTRACTED_DLL_BYTES:
                                raise RuntimeError("加速包解压总体积超出安全上限，已中止。")
                            out_fh.write(chunk)
                    os.replace(tmp, dst)
                except Exception:
                    tmp.unlink(missing_ok=True)
                    raise
                extracted.append(dst)
                pct = 80 + int(round((idx / total_items) * 12))
                self._publish_progress(
                    stage="extracting",
                    percent=pct,
                    message=f"正在解压核心加速库 {canonical_name} ({idx}/{total_items})...",
                )
        return extracted

    def _install_worker(
        self,
        *,
        wheel_url: str | None = None,
        local_wheel_path: Path | None = None,
    ) -> None:
        tmp_wheel: Path | None = None
        try:
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            if local_wheel_path is not None:
                if not local_wheel_path.is_file():
                    raise FileNotFoundError(f"找不到指定的本地 CUDA 加速包：{local_wheel_path}")
                self._publish_progress(
                    stage="extracting",
                    percent=78,
                    message="正在从本地加速包解压 RTX CUDA 核心运行库...",
                )
                self._extract_dlls_from_wheel(local_wheel_path)
            else:
                expected_sha256 = ""
                total_size = 0
                resolved_url = (wheel_url or "").strip()
                if not resolved_url:
                    self._publish_progress(
                        stage="resolving",
                        percent=5,
                        message=f"正在解析官方 {CUBLAS_PACKAGE}=={CUBLAS_VERSION} 下载地址...",
                    )
                    resolved_url, expected_sha256, total_size = self._resolve_wheel_url()

                tmp_wheel = self.runtime_dir / "_nvidia_cublas_cu12.whl.tmp"
                self._publish_progress(
                    stage="downloading",
                    percent=10,
                    message="正在下载 RTX CUDA 12 核心加速包（仅保留 cuBLAS 12 运行库）...",
                )
                hasher = hashlib.sha256()
                downloaded = 0
                last_reported_pct = 10

                with (
                    self._open_url(resolved_url, timeout=120.0) as resp,
                    tmp_wheel.open("wb") as fh,
                ):
                    if _exceeds_content_length(
                        getattr(resp, "headers", None), MAX_WHEEL_DOWNLOAD_BYTES
                    ):
                        raise ValueError(
                            f"CUDA wheel declares Content-Length exceeding {MAX_WHEEL_DOWNLOAD_BYTES} byte cap."
                        )
                    if total_size <= 0:
                        try:
                            total_size = int(resp.headers.get("Content-Length") or 0)
                        except (AttributeError, TypeError, ValueError):
                            total_size = 0
                    while True:
                        chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_WHEEL_DOWNLOAD_BYTES:
                            raise ValueError(
                                f"CUDA wheel download exceeded {MAX_WHEEL_DOWNLOAD_BYTES} byte cap."
                            )
                        fh.write(chunk)
                        hasher.update(chunk)
                        if total_size > 0:
                            pct = 10 + int(round((downloaded / total_size) * 68))
                            pct = min(78, max(10, pct))
                            if pct >= last_reported_pct + 3 or pct == 78:
                                last_reported_pct = pct
                                dl_mb = downloaded / (1024.0 * 1024.0)
                                tot_mb = total_size / (1024.0 * 1024.0)
                                self._publish_progress(
                                    stage="downloading",
                                    percent=pct,
                                    message=f"正在下载 RTX CUDA 加速包 {dl_mb:.1f} / {tot_mb:.1f} MB...",
                                )

                if expected_sha256 and hasher.hexdigest().lower() != expected_sha256:
                    raise RuntimeError("CUDA 加速包 SHA-256 校验失败，请重试下载。")

                self._publish_progress(
                    stage="extracting",
                    percent=80,
                    message="下载完成，正在提取 cublas64_12.dll 与 cublasLt64_12.dll...",
                )
                self._extract_dlls_from_wheel(tmp_wheel)

            self._publish_progress(
                stage="verifying",
                percent=95,
                message="正在注册 DLL 目录并即时激活 RTX GPU 加速...",
            )
            register_cuda_dll_directories(data_dir=self.data_dir)
            gpu = detect_gpu_info(force_refresh=True)
            rt = inspect_cuda_runtime_status(data_dir=self.data_dir)

            if gpu.cuda_ready:
                msg = f"RTX GPU 加速已就绪（{gpu.cuda_status_text}，占用 {rt['cuda_runtime_mb']:.1f} MB）"
            else:
                msg = (
                    f"CUDA 核心库已安装（占用 {rt['cuda_runtime_mb']:.1f} MB），"
                    f"当前状态：{gpu.cuda_status_text}"
                )
            self._publish_progress(
                stage="ready",
                percent=100,
                message=msg,
                cuda_ready=gpu.cuda_ready,
                cuda_runtime_mb=rt["cuda_runtime_mb"],
            )
        except Exception as exc:
            logger.warning("On-demand CUDA runtime install failed: %s", exc)
            self._publish_progress(
                stage="error",
                percent=0,
                message=f"RTX GPU 加速包安装失败：{exc}",
            )
        finally:
            if tmp_wheel is not None:
                try:
                    tmp_wheel.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                self._installing = False

    def start_install(
        self,
        *,
        wheel_url: str | None = None,
        local_wheel_path: str | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Trigger background (or synchronous for tests) installation of cuBLAS 12 DLLs."""
        if wheel_url and wheel_url.strip():
            _validate_https_download_url(wheel_url)
        if local_wheel_path and local_wheel_path.strip():
            local_candidate = Path(local_wheel_path.strip())
            if not local_candidate.is_file():
                raise FileNotFoundError(f"找不到指定的本地 CUDA 加速包：{local_candidate}")

        rt = inspect_cuda_runtime_status(data_dir=self.data_dir)
        if rt["cuda_runtime_installed"] and not wheel_url and not local_wheel_path:
            register_cuda_dll_directories(data_dir=self.data_dir)
            gpu = detect_gpu_info(force_refresh=True)
            msg = f"RTX GPU 加速包已安装在本地（占用 {rt['cuda_runtime_mb']:.1f} MB）"
            self._publish_progress(
                stage="ready",
                percent=100,
                message=msg,
                cuda_ready=gpu.cuda_ready,
                cuda_runtime_mb=rt["cuda_runtime_mb"],
            )
            return {
                "ok": True,
                "status": "ready",
                "cuda_ready": gpu.cuda_ready,
                "cuda_runtime_installed": True,
                "cuda_runtime_mb": rt["cuda_runtime_mb"],
                "cuda_runtime_dir": rt["cuda_runtime_dir"],
                "message": msg,
            }

        with self._lock:
            if self._installing:
                return {
                    "ok": True,
                    "status": "installing",
                    "cuda_runtime_dir": str(self.runtime_dir),
                    "percent": self._percent,
                    "message": self._message or "正在安装 RTX GPU 加速包...",
                }
            self._installing = True
            self._stage = "resolving"
            self._percent = 2
            self._message = "准备安装 RTX GPU 加速包..."

        local_p = Path(local_wheel_path) if local_wheel_path else None
        if sync:
            self._install_worker(wheel_url=wheel_url, local_wheel_path=local_p)
            rt_after = inspect_cuda_runtime_status(data_dir=self.data_dir)
            gpu_after = detect_gpu_info()
            with self._lock:
                st = self._stage
                msg = self._message
            return {
                "ok": st == "ready",
                "status": st,
                "cuda_ready": gpu_after.cuda_ready,
                "cuda_runtime_installed": rt_after["cuda_runtime_installed"],
                "cuda_runtime_mb": rt_after["cuda_runtime_mb"],
                "cuda_runtime_dir": rt_after["cuda_runtime_dir"],
                "message": msg,
            }

        t = threading.Thread(
            target=self._install_worker,
            kwargs={"wheel_url": wheel_url, "local_wheel_path": local_p},
            name="cuda-runtime-installer",
            daemon=True,
        )
        self._thread = t
        t.start()
        return {
            "ok": True,
            "status": "installing",
            "cuda_runtime_dir": str(self.runtime_dir),
            "message": "已开始后台下载并安装 RTX GPU 加速包...",
        }

    def remove_cuda(self) -> dict[str, Any]:
        """Remove per-user on-demand CUDA DLLs to reclaim ~735 MB disk space."""
        with self._lock:
            if self._installing:
                return {
                    "ok": False,
                    "error": "CUDA 加速包正在安装中，请等待完成后再移除。",
                }

        rt_before = inspect_cuda_runtime_status(data_dir=self.data_dir)
        before_mb = float(rt_before["cuda_runtime_mb"])
        deferred = False
        removed_any = False

        if self.runtime_dir.is_dir():
            for item in list(self.runtime_dir.iterdir()):
                if not item.is_file():
                    continue
                if item.name == CUDA_PENDING_REMOVE_MARKER:
                    continue
                if item.suffix.lower() in {".dll", ".tmp"}:
                    try:
                        item.unlink()
                        removed_any = True
                    except PermissionError:
                        deferred = True
                    except OSError:
                        deferred = True

        if deferred:
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            (self.runtime_dir / CUDA_PENDING_REMOVE_MARKER).write_text(
                "1", encoding="utf-8", newline="\n"
            )
            msg = "GPU 运行库当前已被进程映射锁定，已标记在下次重启软件时自动删除释放空间。"
        elif removed_any or before_mb > 0:
            (self.runtime_dir / CUDA_PENDING_REMOVE_MARKER).unlink(missing_ok=True)
            msg = f"已移除本地 RTX GPU 加速包，释放约 {before_mb:.1f} MB 磁盘空间。"
        else:
            msg = "本地未安装独立 RTX GPU 加速包，无需清理。"

        gpu_after = detect_gpu_info(force_refresh=True)
        rt_after = inspect_cuda_runtime_status(data_dir=self.data_dir)
        freed_mb = round(max(0.0, before_mb - float(rt_after["cuda_runtime_mb"])), 1)

        self._publish_progress(
            stage="removed",
            percent=0,
            message=msg,
            cuda_ready=gpu_after.cuda_ready,
            cuda_runtime_mb=rt_after["cuda_runtime_mb"],
        )
        return {
            "ok": True,
            "removed": removed_any and not deferred,
            "deferred_until_restart": deferred,
            "freed_mb": freed_mb,
            "cuda_runtime_installed": rt_after["cuda_runtime_installed"],
            "cuda_runtime_mb": rt_after["cuda_runtime_mb"],
            "cuda_runtime_source": rt_after["cuda_runtime_source"],
            "cuda_ready": gpu_after.cuda_ready,
            "message": msg,
        }

    def get_status(
        self,
        *,
        asr_model: str,
        asr_model_loaded: bool,
        asr_device_active: str,
        asr_device_label: str,
        idle_unload_s: int,
        last_latency_ms: int,
    ) -> dict[str, Any]:
        """Return full lightweight runtime, memory RSS, GPU & FFmpeg status snapshot."""
        gpu = detect_gpu_info()
        rt = inspect_cuda_runtime_status(data_dir=self.data_dir)
        ffmpeg_path = resolve_binary("ffmpeg")
        with self._lock:
            installing = self._installing
            stage = self._stage
            percent = self._percent
            message = self._message

        return {
            "ok": True,
            "version": __version__,
            "memory_rss_mb": get_process_memory_rss_mb(),
            "asr_model": asr_model,
            "asr_model_loaded": bool(asr_model_loaded),
            "asr_device_active": asr_device_active,
            "asr_device_label": asr_device_label,
            "idle_unload_s": int(idle_unload_s),
            "gpu_available": gpu.gpu_available,
            "gpu_name": gpu.gpu_name,
            "vram_mb": gpu.vram_mb,
            "cublas_available": gpu.cublas_available,
            "cuda_ready": gpu.cuda_ready,
            "cuda_status_text": gpu.cuda_status_text,
            "cuda_runtime_dir": rt["cuda_runtime_dir"],
            "cuda_runtime_installed": rt["cuda_runtime_installed"],
            "cuda_runtime_source": rt["cuda_runtime_source"],
            "cuda_runtime_mb": rt["cuda_runtime_mb"],
            "cuda_installing": installing,
            "cuda_install_stage": stage,
            "cuda_install_percent": percent,
            "cuda_install_message": message,
            "ffmpeg_ok": bool(ffmpeg_path),
            "ffmpeg_path": ffmpeg_path or "",
            "av_available": is_av_available(),
            "last_latency_ms": int(last_latency_ms),
        }


__all__ = [
    "CUBLAS_PACKAGE",
    "CUBLAS_VERSION",
    "CudaRuntimeManager",
]
