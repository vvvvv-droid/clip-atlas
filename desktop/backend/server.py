"""Lightweight stdlib ThreadingHTTPServer for ClipAtlas Studio (JSON API, SSE, static UI, Range media)."""

from __future__ import annotations

import argparse
import json
import logging
import math
import mimetypes
import queue
import re
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from clip_atlas.errors import ClipAtlasError

from backend import (
    __version__,
    default_data_dir,
    default_output_dir,
    find_demo_media,
    inspect_cuda_runtime_status,
    resolve_binary,
    resolve_ui_dir,
)
from backend.asr_engine import FasterWhisperASR, detect_gpu_info, list_available_models
from backend.atlas_bridge import (
    PreviewRegistry,
    RecentAtlasStore,
    build_atlas_from_input,
    export_live_session_to_atlas,
    export_live_session_to_file,
)
from backend.audio_capture import list_audio_devices
from backend.live_pipeline import LivePipelineController, SettingsStore, SSEBroadcaster
from backend.local_mt import LocalMTManager, detect_local_servers
from backend.runtime_manager import CudaRuntimeManager
from backend.translator import (
    PROVIDER_PRESETS,
    TRANSLATION_STYLES,
    SubtitleTranslator,
    TranslatorConfig,
    format_glossary_text,
    get_preset_by_id,
    is_localhost_url,
    parse_glossary,
)

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_MAX_JSON_BODY_BYTES = 1_048_576  # 1 MB
_DIRECT_STATIC_NAMES = frozenset({"styles.css", "app.js", "overlay.js", "favicon.ico", "icon.svg"})


def _is_loopback_host_header(raw_host: str) -> bool:
    host = (raw_host or "").strip()
    if not host:
        return True
    if any(ch in host for ch in ("@", "/", "\\", "?", "#")):
        return False
    try:
        parsed = urllib.parse.urlsplit(f"http://{host}")
        _ = parsed.port
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        return False
    return (
        parsed.username is None
        and parsed.password is None
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
    )


def _is_loopback_origin(raw_origin: str) -> bool:
    origin = (raw_origin or "").strip()
    if not origin or any(ch in origin for ch in ("@", "?", "#")):
        return False
    try:
        parsed = urllib.parse.urlsplit(origin)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        return False
    return (
        parsed.username is None
        and parsed.password is None
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


def _url_origin_tuple(raw_url: str) -> tuple[str, str, int] | None:
    text = (raw_url or "").strip()
    if not text:
        return None
    try:
        parsed = urllib.parse.urlsplit(text)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, effective_port)


def _optional_str_field(payload: dict[str, Any], key: str) -> str | None:
    val = payload.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"参数 {key} 必须为字符串。")
    return val


def _parse_int_field(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"参数 {label} 必须为整数。")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效的整数参数 {label}。") from exc


def _parse_finite_float_field(raw: Any, label: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"参数 {label} 必须为数字。")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效的数字参数 {label}。") from exc
    if not math.isfinite(val):
        raise ValueError(f"参数 {label} 不能为 NaN 或无穷大。")
    return val


mimetypes.add_type("application/javascript; charset=utf-8", ".js")
mimetypes.add_type("text/css; charset=utf-8", ".css")
mimetypes.add_type("image/svg+xml", ".svg")


class _StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        app_ctx: StudioAppContext,
    ) -> None:
        self.app_ctx = app_ctx
        super().__init__(server_address, handler_cls)


class StudioAppContext:
    """Shared backend state attached to the HTTP server instance."""

    def __init__(
        self,
        *,
        ui_dir: Path | None = None,
        data_dir: Path | None = None,
        output_dir: Path | None = None,
        asr_engine: FasterWhisperASR | None = None,
        translator: SubtitleTranslator | None = None,
    ) -> None:
        self.ui_dir = resolve_ui_dir(ui_dir)
        self.data_dir = default_data_dir(data_dir)
        self.output_dir = default_output_dir(output_dir)
        self.settings_store = SettingsStore(data_dir=self.data_dir)
        self.broadcaster = SSEBroadcaster()
        self.pipeline = LivePipelineController(
            settings_store=self.settings_store,
            broadcaster=self.broadcaster,
            asr_engine=asr_engine,
            translator=translator,
        )
        self.runtime_manager = CudaRuntimeManager(
            data_dir=self.data_dir,
            broadcaster=self.broadcaster,
        )
        self.local_mt = LocalMTManager(
            data_dir=self.data_dir,
            broadcaster=self.broadcaster,
            idle_unload_s=max(120, self.settings_store.get().idle_unload_s),
        )
        self.registry = PreviewRegistry()
        self.recent_store = RecentAtlasStore(data_dir=self.data_dir)
        self.shutdown_event = threading.Event()


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse HTTP Range header into inclusive ``(start, end)`` bounds, or None if unsatisfiable."""
    if file_size <= 0:
        return None
    match = _RANGE_RE.match(range_header.strip())
    if not match:
        return None
    raw_start, raw_end = match.group(1), match.group(2)
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
        return start, end
    start = int(raw_start)
    end = int(raw_end) if raw_end else file_size - 1
    if start >= file_size:
        return None
    end = min(end, file_size - 1)
    if end < start:
        return None
    return start, end


class StudioRequestHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 request handler for static UI, REST JSON API, SSE stream, and Range media."""

    protocol_version = "HTTP/1.1"
    server: _StudioHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("HTTP %s - " + format, self.address_string(), *args)

    @property
    def ctx(self) -> StudioAppContext:
        return self.server.app_ctx

    def _cors_origin(self) -> str | None:
        origin = (self.headers.get("Origin") or "").strip()
        if origin and _is_loopback_origin(origin):
            return origin
        return None

    def _drain_small_body(self) -> None:
        """Drain small unread POST bodies before early 403/415 close to avoid Win32 TCP RST."""
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            return
        if 0 < length <= 65_536:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _check_request_security(self, *, is_mutation: bool, api_route: bool) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if host and not _is_loopback_host_header(host):
            if is_mutation:
                self._drain_small_body()
            self._send_json({"ok": False, "error": "Forbidden Host header."}, status=403)
            return False
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site" and (is_mutation or api_route):
            if is_mutation:
                self._drain_small_body()
            self._send_json({"ok": False, "error": "Forbidden cross-site request."}, status=403)
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _is_loopback_origin(origin):
            if is_mutation or api_route:
                if is_mutation:
                    self._drain_small_body()
                self._send_json(
                    {"ok": False, "error": "Forbidden cross-origin request."}, status=403
                )
                return False
        if is_mutation and origin:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            has_body = raw_len not in ("", "0")
            if has_body:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._drain_small_body()
                    self._send_json(
                        {"ok": False, "error": "Content-Type must be application/json."},
                        status=415,
                    )
                    return False
        return True

    def _send_common_headers(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS, HEAD")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("X-Content-Type-Options", "nosniff")

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        *,
        status: int = 200,
        cache_control: str = "no-cache",
    ) -> None:
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length < 0 or length > _MAX_JSON_BODY_BYTES:
            raise ValueError("Request body too large.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object payload.")
        return data

    def do_OPTIONS(self) -> None:
        host = (self.headers.get("Host") or "").strip()
        if host and not _is_loopback_host_header(host):
            self._send_json({"ok": False, "error": "Forbidden Host header."}, status=403)
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_common_headers()
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self) -> None:
        self._dispatch_get(head_only=True)

    def do_GET(self) -> None:
        self._dispatch_get(head_only=False)

    def do_PATCH(self) -> None:
        self._dispatch_mutation()

    def do_POST(self) -> None:
        self._dispatch_mutation()

    def _dispatch_get(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not self._check_request_security(is_mutation=False, api_route=path.startswith("/api/")):
            return

        try:
            if path == "/api/health":
                self._handle_health()
                return
            if path == "/api/runtime/status":
                self._handle_runtime_status()
                return
            if path == "/api/devices":
                qs = urllib.parse.parse_qs(parsed.query)
                refresh = qs.get("refresh", ["0"])[0].lower() in {"1", "true", "yes"}
                self._handle_devices(force_refresh=refresh)
                return
            if path == "/api/models":
                self._handle_models()
                return
            if path == "/api/translator/presets":
                self._handle_translator_presets()
                return
            if path == "/api/translator/detect-local":
                self._handle_translator_detect_local()
                return
            if path == "/api/translator/local-mt/status":
                self._handle_local_mt_status()
                return
            if path == "/api/settings":
                self._handle_get_settings()
                return
            if path == "/api/live/history":
                self._send_json(self.ctx.pipeline.get_history())
                return
            if path == "/api/atlas/recent":
                items = self.ctx.recent_store.list_items(self.ctx.registry)
                self._send_json({"ok": True, "items": items})
                return
            if path == "/api/live/stream":
                if head_only:
                    self.send_response(200)
                    self._send_common_headers()
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                else:
                    self._handle_live_stream()
                return
            if path.startswith("/api/atlas/preview/"):
                token = path.removeprefix("/api/atlas/preview/").strip("/")
                self._handle_atlas_preview(token)
                return
            if path.startswith("/api/atlas/media/"):
                token = path.removeprefix("/api/atlas/media/").strip("/")
                self._handle_atlas_media(token, head_only=head_only)
                return

            # Static UI routes.
            if path in ("/", "/index.html"):
                self._serve_ui_file("index.html")
                return
            if path in ("/overlay", "/overlay.html"):
                self._serve_ui_file("overlay.html")
                return
            if path.startswith("/static/"):
                rel = path.removeprefix("/static/")
                self._serve_ui_file(rel)
                return
            stripped = path.lstrip("/")
            if stripped in _DIRECT_STATIC_NAMES:
                self._serve_ui_file(stripped)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, status=404)
        except Exception as exc:
            logger.exception("GET %s failed", path)
            self._send_json({"ok": False, "error": str(exc)}, status=500)

    def _dispatch_mutation(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not self._check_request_security(is_mutation=True, api_route=True):
            return

        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return

        try:
            if path.startswith("/api/live/segments/"):
                raw_id = path.removeprefix("/api/live/segments/").strip("/")
                self._handle_live_segment_patch(raw_id, payload)
                return
            if path == "/api/settings":
                self._handle_post_settings(payload)
                return
            if path == "/api/runtime/release-memory":
                self._handle_runtime_release_memory()
                return
            if path == "/api/runtime/install-cuda":
                self._handle_runtime_install_cuda(payload)
                return
            if path == "/api/runtime/remove-cuda":
                self._handle_runtime_remove_cuda()
                return
            if path == "/api/models/preload":
                model_name = str(payload.get("model") or payload.get("id") or "").strip()
                self._send_json(self.ctx.pipeline.preload_model(model_name))
                return
            if path == "/api/translator/test":
                self._handle_translator_test(payload)
                return
            if path == "/api/translator/local-mt/install":
                self._handle_local_mt_install(payload)
                return
            if path == "/api/translator/local-mt/stop":
                self._handle_local_mt_stop()
                return
            if path == "/api/live/retranslate":
                self._handle_live_retranslate(payload)
                return
            if path == "/api/live/start":
                self._handle_live_start(payload)
                return
            if path == "/api/live/stop":
                self._send_json(self.ctx.pipeline.stop())
                return
            if path == "/api/live/clear":
                count = self.ctx.pipeline.clear()
                self._send_json({"ok": True, "segments_count": count})
                return
            if path == "/api/live/star":
                self._handle_live_star(payload)
                return
            if path == "/api/live/edit":
                self._handle_live_edit(payload)
                return
            if path in ("/api/live/export-file", "/api/live/export"):
                self._handle_live_export_file(payload)
                return
            if path == "/api/live/export-atlas":
                self._handle_live_export_atlas(payload)
                return
            if path == "/api/atlas/build":
                self._handle_atlas_build(payload)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, status=404)
        except (ValueError, TypeError, OSError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except ClipAtlasError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("%s %s failed", self.command, path)
            self._send_json({"ok": False, "error": str(exc)}, status=500)

    def _handle_health(self) -> None:
        gpu = detect_gpu_info()
        cuda_rt = inspect_cuda_runtime_status(data_dir=self.ctx.data_dir)
        ffmpeg_path = resolve_binary("ffmpeg")
        demo_path = find_demo_media()
        _devs, _def_id, wasapi_ok, _warn = list_audio_devices()
        settings = self.ctx.settings_store.get()
        rt = self.ctx.pipeline.runtime_telemetry()
        self._send_json(
            {
                "ok": True,
                "version": __version__,
                "gpu_available": gpu.gpu_available,
                "gpu_name": gpu.gpu_name,
                "cublas_available": gpu.cublas_available,
                "cuda_ready": gpu.cuda_ready,
                "cuda_status_text": gpu.cuda_status_text,
                "cuda_runtime_installed": cuda_rt["cuda_runtime_installed"],
                "cuda_runtime_source": cuda_rt["cuda_runtime_source"],
                "cuda_runtime_mb": cuda_rt["cuda_runtime_mb"],
                "asr_backend": "faster-whisper",
                "asr_device": settings.device_mode,
                "asr_device_active": rt["asr_device_active"],
                "active_asr_device": rt["active_asr_device"],
                "asr_device_label": rt["asr_device_label"],
                "asr_model_loaded": rt["asr_model_loaded"],
                "memory_rss_mb": rt["memory_rss_mb"],
                "idle_unload_s": settings.idle_unload_s,
                "last_latency_ms": rt["last_latency_ms"],
                "ffmpeg_ok": bool(ffmpeg_path),
                "ffmpeg_path": ffmpeg_path or "",
                "wasapi_ok": wasapi_ok,
                "demo_available": demo_path is not None,
                "demo_media_path": str(demo_path) if demo_path is not None else "",
                "default_output_dir": str(self.ctx.output_dir),
            }
        )

    def _handle_runtime_status(self) -> None:
        settings = self.ctx.settings_store.get()
        rt = self.ctx.pipeline.runtime_telemetry()
        payload = self.ctx.runtime_manager.get_status(
            asr_model=settings.asr_model,
            asr_model_loaded=rt["asr_model_loaded"],
            asr_device_active=rt["asr_device_active"],
            asr_device_label=rt["asr_device_label"],
            idle_unload_s=settings.idle_unload_s,
            last_latency_ms=rt["last_latency_ms"],
        )
        self._send_json(payload)

    def _handle_runtime_release_memory(self) -> None:
        res = self.ctx.pipeline.release_memory()
        status_code = int(res.pop("status_code", 200 if res.get("ok") else 400))
        if res.get("ok") and self.ctx.local_mt.is_running():
            self.ctx.local_mt.stop()
            res["local_mt_stopped"] = True
        self._send_json(res, status=status_code)

    def _handle_runtime_install_cuda(self, payload: dict[str, Any]) -> None:
        wheel_url = str(payload.get("wheel_url") or "").strip() or None
        local_wheel = str(payload.get("local_wheel_path") or "").strip() or None
        sync = bool(payload.get("sync", False))
        res = self.ctx.runtime_manager.start_install(
            wheel_url=wheel_url, local_wheel_path=local_wheel, sync=sync
        )
        self._send_json(res, status=200 if res.get("ok") else 400)

    def _handle_runtime_remove_cuda(self) -> None:
        res = self.ctx.runtime_manager.remove_cuda()
        self._send_json(res, status=200 if res.get("ok") else 409)

    def _handle_devices(self, *, force_refresh: bool = False) -> None:
        devices, default_id, wasapi_ok, warning = list_audio_devices(force_refresh=force_refresh)
        self._send_json(
            {
                "ok": True,
                "devices": [d.to_dict() for d in devices],
                "default_device_id": default_id,
                "wasapi_available": wasapi_ok,
                "warning": warning,
            }
        )

    def _handle_models(self) -> None:
        settings = self.ctx.settings_store.get()
        cache_dir = self.ctx.pipeline.asr.cache_dir
        models = list_available_models(cache_dir=cache_dir)
        self._send_json(
            {
                "ok": True,
                "active_model": settings.asr_model,
                "cache_dir": str(cache_dir),
                "hf_mirror": settings.hf_mirror,
                "hf_mirror_enabled": settings.hf_mirror == "on",
                "models": models,
                "provider_presets": list(PROVIDER_PRESETS),
                "translation_styles": list(TRANSLATION_STYLES),
            }
        )

    def _handle_translator_presets(self) -> None:
        self._send_json(
            {
                "ok": True,
                "presets": list(PROVIDER_PRESETS),
                "styles": list(TRANSLATION_STYLES),
            }
        )

    def _handle_translator_detect_local(self) -> None:
        res = detect_local_servers(local_mt_manager=self.ctx.local_mt)
        self._send_json(res)

    def _handle_local_mt_status(self) -> None:
        self._send_json({"ok": True, **self.ctx.local_mt.get_status()})

    def _handle_local_mt_install(self, payload: dict[str, Any]) -> None:
        settings = self.ctx.settings_store.get()
        res = self.ctx.local_mt.start_install(
            hf_mirror=str(payload.get("hf_mirror") or settings.hf_mirror),
            local_server_zip=str(payload.get("local_server_zip") or "").strip() or None,
            local_model_path=str(payload.get("local_model_path") or "").strip() or None,
            sync=bool(payload.get("sync", False)),
        )
        self._send_json(res, status=200 if res.get("ok") else 400)

    def _handle_local_mt_stop(self) -> None:
        res = self.ctx.local_mt.stop()
        self._send_json(res)

    def _handle_live_retranslate(self, payload: dict[str, Any]) -> None:
        raw_ids = payload.get("segment_ids")
        seg_ids: list[int] | None = None
        if raw_ids is not None:
            if not isinstance(raw_ids, list):
                raise ValueError("参数 segment_ids 必须为数组。")
            seg_ids = [_parse_int_field(x, "segment_ids[]") for x in raw_ids]
        only_unrefined = bool(payload.get("only_unrefined", False))
        res = self.ctx.pipeline.retranslate_segments(
            segment_ids=seg_ids, only_unrefined=only_unrefined
        )
        self._send_json(res, status=200 if res.get("ok") else 400)

    def _handle_translator_test(self, payload: dict[str, Any]) -> None:
        current = self.ctx.settings_store.get()

        raw_glossary = payload.get("glossary")
        if raw_glossary is None:
            effective_glossary = current.glossary
        elif isinstance(raw_glossary, str):
            effective_glossary = raw_glossary
        else:
            effective_glossary = format_glossary_text(parse_glossary(raw_glossary))

        preset_id = str(payload.get("translator_preset") or "").strip().lower()
        preset_meta = get_preset_by_id(preset_id) if preset_id else None

        raw_mode = str(payload.get("translator_mode") or "").strip().lower()
        if not raw_mode and preset_meta is not None:
            raw_mode = str(preset_meta.get("translator_mode") or "").strip().lower()
        mode = raw_mode or current.translator_mode

        raw_base = (
            payload.get("api_base")
            or payload.get("api_base_url")
            or (preset_meta.get("api_base") if preset_meta and preset_meta.get("api_base") else "")
            or current.api_base
        )

        # Only inherit saved cloud API key when targeting the EXACT SAME saved origin
        # (never leak saved keys to localhost, free/ollama, or a different provider host!).
        incoming_key = str(payload.get("api_key") or "").strip()
        has_explicit_key = (
            bool(incoming_key) and "••••" not in incoming_key and incoming_key != "****"
        )
        target_origin = _url_origin_tuple(str(raw_base))
        saved_origin = _url_origin_tuple(current.api_base)
        if has_explicit_key:
            effective_key = incoming_key
        elif (
            mode == "openai"
            and not is_localhost_url(str(raw_base))
            and target_origin is not None
            and target_origin == saved_origin
        ):
            effective_key = current.api_key
        else:
            effective_key = ""
        raw_model = (
            payload.get("api_model")
            or payload.get("model")
            or (
                preset_meta.get("api_model") if preset_meta and preset_meta.get("api_model") else ""
            )
            or current.api_model
        )
        raw_ollama_base = (
            payload.get("ollama_base")
            or (
                preset_meta.get("ollama_base")
                if preset_meta and preset_meta.get("ollama_base")
                else ""
            )
            or current.ollama_base
        )
        raw_ollama_model = (
            payload.get("ollama_model")
            or (payload.get("model") if mode == "ollama" else "")
            or (
                preset_meta.get("ollama_model")
                if preset_meta and preset_meta.get("ollama_model")
                else ""
            )
            or current.ollama_model
        )
        style = str(payload.get("translation_style") or current.translation_style).strip().lower()
        punct = (
            str(payload.get("subtitle_punctuation") or current.subtitle_punctuation).strip().lower()
        )
        fallback_flag = (
            bool(payload["fallback_to_free"])
            if "fallback_to_free" in payload
            else current.fallback_to_free
        )

        cfg = TranslatorConfig(
            mode=mode,
            api_base=str(raw_base).strip(),
            api_key=effective_key,
            api_model=str(raw_model).strip(),
            ollama_base=str(raw_ollama_base).strip(),
            ollama_model=str(raw_ollama_model).strip(),
            glossary=effective_glossary,
            style=style,
            subtitle_punctuation=punct,
            fallback_to_free=fallback_flag,
            context_window=current.translation_context_window,
            asr_filler_cleanup=current.asr_filler_cleanup,
            preset=preset_id or current.translator_preset,
        )
        sample = str(
            payload.get("sample_text")
            or payload.get("text")
            or "Honestly, once you see how attention works, it's a total no-brainer."
        ).strip()
        res = self.ctx.pipeline.translator.test_connection(sample_text=sample, config_override=cfg)
        self._send_json(res, status=200 if res.get("ok") else 400)

    def _handle_get_settings(self) -> None:
        data = self.ctx.settings_store.get().to_public_dict()
        rt = self.ctx.pipeline.runtime_telemetry()
        self._send_json({"ok": True, **data, **rt})

    def _handle_post_settings(self, payload: dict[str, Any]) -> None:
        updated = self.ctx.settings_store.update(payload)
        self.ctx.pipeline.apply_settings(updated)
        self.ctx.local_mt.set_idle_unload_s(updated.idle_unload_s)
        rt = self.ctx.pipeline.runtime_telemetry()
        self._send_json({"ok": True, **updated.to_public_dict(), **rt})

    def _handle_live_start(self, payload: dict[str, Any]) -> None:
        raw_device = payload.get("device_id")
        device_id = (
            str(raw_device).strip() if isinstance(raw_device, str) and raw_device.strip() else None
        )
        raw_media = payload.get("media_path")
        media_path = (
            str(raw_media).strip() if isinstance(raw_media, str) and raw_media.strip() else None
        )
        raw_rate = payload.get("playback_rate")
        playback_rate = (
            None if raw_rate is None else _parse_finite_float_field(raw_rate, "playback_rate")
        )
        raw_pacing = payload.get("pacing")
        pacing = (
            str(raw_pacing).strip() if isinstance(raw_pacing, str) and raw_pacing.strip() else None
        )
        raw_max_dur = payload.get("max_duration_s")
        max_duration_s = (
            None
            if raw_max_dur is None
            else _parse_finite_float_field(raw_max_dur, "max_duration_s")
        )
        raw_interval = payload.get("mock_interval_ms")
        mock_interval = (
            250 if raw_interval is None else _parse_int_field(raw_interval, "mock_interval_ms")
        )
        res = self.ctx.pipeline.start(
            device_id=device_id,
            source_mode=str(payload.get("source_mode") or "loopback"),
            media_path=media_path,
            playback_rate=playback_rate,
            pacing=pacing,
            max_duration_s=max_duration_s,
            mock_interval_ms=mock_interval,
        )
        self._send_json(res)

    def _handle_live_segment_patch(self, raw_id: str, payload: dict[str, Any]) -> None:
        try:
            seg_id = int(raw_id)
        except ValueError as exc:
            raise ValueError(f"无效的字幕 id：{raw_id}") from exc
        starred = (
            None
            if "starred" not in payload or payload["starred"] is None
            else bool(payload["starred"])
        )
        en = str(payload["en"]) if "en" in payload and payload["en"] is not None else None
        zh = str(payload["zh"]) if "zh" in payload and payload["zh"] is not None else None
        if starred is None and en is None and zh is None:
            raise ValueError("请提供 starred、en 或 zh 中至少一个字段。")
        self._send_json(self.ctx.pipeline.mutate_segment(seg_id, starred=starred, en=en, zh=zh))

    def _handle_live_star(self, payload: dict[str, Any]) -> None:
        if "id" not in payload:
            raise ValueError("缺少参数 id。")
        seg_id = _parse_int_field(payload["id"], "id")
        starred = (
            None
            if "starred" not in payload or payload["starred"] is None
            else bool(payload["starred"])
        )
        self._send_json(self.ctx.pipeline.star_segment(seg_id, starred=starred))

    def _handle_live_edit(self, payload: dict[str, Any]) -> None:
        if "id" not in payload:
            raise ValueError("缺少参数 id。")
        seg_id = _parse_int_field(payload["id"], "id")
        en = str(payload["en"]) if "en" in payload and payload["en"] is not None else None
        zh = str(payload["zh"]) if "zh" in payload and payload["zh"] is not None else None
        self._send_json(self.ctx.pipeline.edit_segment(seg_id, en=en, zh=zh))

    def _handle_live_export_file(self, payload: dict[str, Any]) -> None:
        segments, _session_media = self.ctx.pipeline.get_segments_snapshot()
        settings = self.ctx.settings_store.get()
        res = export_live_session_to_file(
            segments=segments,
            fmt=str(payload.get("format") or "srt"),
            title=_optional_str_field(payload, "title"),
            output_path=_optional_str_field(payload, "output_path"),
            output_dir=_optional_str_field(payload, "output_dir"),
            starred_only=bool(payload.get("starred_only", False)),
            default_out_dir=self.ctx.output_dir,
            secret_to_guard=settings.api_key,
        )
        self._send_json(res)

    def _handle_live_export_atlas(self, payload: dict[str, Any]) -> None:
        segments, session_media = self.ctx.pipeline.get_segments_snapshot()
        raw_media = (_optional_str_field(payload, "media_path") or "").strip()
        override_media = Path(raw_media) if raw_media else session_media
        settings = self.ctx.settings_store.get()
        res = export_live_session_to_atlas(
            segments=segments,
            title=_optional_str_field(payload, "title"),
            output_path=_optional_str_field(payload, "output_path"),
            output_dir=_optional_str_field(payload, "output_dir"),
            media_path=override_media,
            default_out_dir=self.ctx.output_dir,
            registry=self.ctx.registry,
            recent_store=self.ctx.recent_store,
            secret_to_guard=settings.api_key,
        )
        self._send_json(res)

    def _handle_atlas_build(self, payload: dict[str, Any]) -> None:
        raw_subs = payload.get("subtitle_paths")
        if raw_subs is not None and not isinstance(raw_subs, list):
            raise ValueError("参数 subtitle_paths 必须为数组。")
        sub_list = [str(s) for s in raw_subs] if isinstance(raw_subs, list) else None
        raw_ep = payload.get("episode")
        episode = 0 if raw_ep is None or raw_ep == "" else _parse_int_field(raw_ep, "episode")
        settings = self.ctx.settings_store.get()
        res = build_atlas_from_input(
            input_target=(_optional_str_field(payload, "input_target") or ""),
            subtitle_paths=sub_list,
            title=_optional_str_field(payload, "title"),
            download=bool(payload.get("download", False)),
            rss=bool(payload.get("rss", False)),
            episode=episode,
            output_dir=_optional_str_field(payload, "output_dir"),
            output_path=_optional_str_field(payload, "output_path"),
            default_out_dir=self.ctx.output_dir,
            registry=self.ctx.registry,
            recent_store=self.ctx.recent_store,
            secret_to_guard=settings.api_key,
        )
        self._send_json(res)

    def _write_sse_event(self, event: dict[str, Any]) -> None:
        line = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
        self.wfile.write(line)
        self.wfile.flush()

    def _handle_live_stream(self) -> None:
        sub_queue = self.ctx.broadcaster.subscribe()
        try:
            self.send_response(200)
            self._send_common_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()

            self._write_sse_event(self.ctx.pipeline.current_status_event())
            self._write_sse_event(self.ctx.settings_store.get().to_overlay_event())
            latest = self.ctx.pipeline.latest_subtitle_event()
            if latest is not None:
                self._write_sse_event(latest)

            last_ping = 0.0
            while not self.ctx.shutdown_event.is_set():
                try:
                    event = sub_queue.get(timeout=0.5)
                    if event is None:
                        break
                    self._write_sse_event(event)
                except queue.Empty:
                    last_ping += 0.5
                    if last_ping >= 15.0:
                        last_ping = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.ctx.broadcaster.unsubscribe(sub_queue)

    def _handle_atlas_preview(self, token: str) -> None:
        html_path = self.ctx.registry.get_html(token)
        if html_path is None:
            self._send_json({"ok": False, "error": "预览页面不存在或已过期。"}, status=404)
            return
        body = html_path.read_bytes()
        self._send_bytes(body, "text/html; charset=utf-8", cache_control="no-cache")

    def _handle_atlas_media(self, token: str, *, head_only: bool) -> None:
        media_path = self.ctx.registry.get_media(token)
        if media_path is None:
            self._send_json({"ok": False, "error": "未找到对应的本地媒体文件。"}, status=404)
            return

        file_size = media_path.stat().st_size
        mime_type, _ = mimetypes.guess_type(str(media_path))
        content_type = mime_type or "application/octet-stream"
        range_header = self.headers.get("Range")

        if range_header:
            parsed_range = _parse_byte_range(range_header, file_size)
            if parsed_range is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self._send_common_headers()
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            start, end = parsed_range
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self._send_common_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self._stream_file_slice(media_path, start, length)
            return

        self.send_response(HTTPStatus.OK)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(file_size))
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            self._stream_file_slice(media_path, 0, file_size)

    def _stream_file_slice(self, path: Path, offset: int, length: int) -> None:
        chunk_size = 65_536
        remaining = length
        try:
            with path.open("rb") as fh:
                fh.seek(offset)
                while remaining > 0:
                    data = fh.read(min(chunk_size, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _serve_ui_file(self, relative_path: str) -> None:
        if "\x00" in relative_path:
            self._send_json({"ok": False, "error": "Forbidden path."}, status=403)
            return
        ui_root = self.ctx.ui_dir.resolve()
        try:
            candidate = (ui_root / relative_path.lstrip("/")).resolve()
            candidate.relative_to(ui_root)
        except (ValueError, OSError):
            self._send_json({"ok": False, "error": "Forbidden path."}, status=403)
            return
        if not candidate.is_file():
            self._send_json(
                {"ok": False, "error": f"UI asset not found: {relative_path}"}, status=404
            )
            return

        mime, _ = mimetypes.guess_type(str(candidate))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") and "charset=" not in content_type:
            content_type = f"{content_type}; charset=utf-8"
        self._send_bytes(candidate.read_bytes(), content_type, cache_control="no-cache")


class ClipAtlasStudioServer:
    """Managed lifecycle wrapper around the local loopback HTTP/SSE server."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        ui_dir: Path | None = None,
        data_dir: Path | None = None,
        output_dir: Path | None = None,
        asr_engine: FasterWhisperASR | None = None,
        translator: SubtitleTranslator | None = None,
    ) -> None:
        self.ctx = StudioAppContext(
            ui_dir=ui_dir,
            data_dir=data_dir,
            output_dir=output_dir,
            asr_engine=asr_engine,
            translator=translator,
        )
        self._httpd = _StudioHTTPServer((host, port), StudioRequestHandler, app_ctx=self.ctx)
        self.host = str(self._httpd.server_address[0])
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start_in_thread(self) -> str:
        """Start serving in a daemon thread and return ``base_url``."""
        if self._thread is not None and self._thread.is_alive():
            return self.base_url
        self.ctx.shutdown_event.clear()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="clip-atlas-studio-http",
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def serve_forever(self) -> None:
        self.ctx.shutdown_event.clear()
        self._httpd.serve_forever(poll_interval=0.25)

    def shutdown(self) -> None:
        """Stop live pipeline, close Keep-Alive sockets & SSE streams, and shut down HTTP server."""
        self.ctx.shutdown_event.set()
        try:
            self.ctx.broadcaster.close_all()
        except Exception:
            pass
        try:
            self.ctx.pipeline.close()
        except Exception:
            pass
        try:
            self.ctx.local_mt.stop()
        except Exception:
            pass
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    ui_dir: Path | None = None,
    data_dir: Path | None = None,
    output_dir: Path | None = None,
    asr_engine: FasterWhisperASR | None = None,
    translator: SubtitleTranslator | None = None,
) -> ClipAtlasStudioServer:
    """Create a configured ClipAtlas Studio loopback server (use ``port=0`` for free port)."""
    return ClipAtlasStudioServer(
        host=host,
        port=port,
        ui_dir=ui_dir,
        data_dir=data_dir,
        output_dir=output_dir,
        asr_engine=asr_engine,
        translator=translator,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="ClipAtlas Studio local HTTP/SSE backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    server = create_server(host=args.host, port=args.port)
    print(f"ClipAtlas Studio backend listening on {server.base_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()


__all__ = [
    "ClipAtlasStudioServer",
    "StudioAppContext",
    "StudioRequestHandler",
    "create_server",
]
