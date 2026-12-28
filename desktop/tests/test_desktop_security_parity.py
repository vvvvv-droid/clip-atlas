"""Desktop security, SSRF, CSRF, Windows fs_safety, LF-parity & resilience regression suite."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import math
import os
import stat
import subprocess
import sys
import threading
import time
import types
import urllib.request
import wave
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from clip_atlas.errors import InputError

from app_main import DesktopBridge, _write_crash_log
from backend import CUDA_PENDING_REMOVE_MARKER
from backend import atlas_bridge as atlas_mod
from backend import audio_capture as audio_mod
from backend import local_mt as local_mt_mod
from backend import runtime_manager as runtime_mod
from backend import server as server_mod
from backend.atlas_bridge import (
    PreviewRegistry,
    RecentAtlasStore,
    _assert_no_secret_leak,
    _auto_detect_sibling_subtitles,
    _format_short_ts,
    _format_vtt_ts,
    _slugify_stem,
    build_atlas_from_input,
    export_live_session_to_atlas,
    export_live_session_to_file,
    write_bilingual_markdown,
    write_bilingual_srt,
    write_bilingual_vtt,
)
from backend.audio_capture import (
    AdaptiveVADChunker,
    AudioMeterFrame,
    MediaFileAudioSource,
    SileroStreamingVAD,
    WasapiLoopbackCapture,
    _StatefulResampler,
    list_audio_devices,
    pcm_to_mono_16k_float32,
    resample_mono_float32,
)
from backend.live_pipeline import LiveSegment, SettingsStore
from backend.local_mt import (
    LocalMTManager,
    _attach_kill_on_close_job,
    _close_job_handle,
)
from backend.local_mt import _SafeHttpsRedirectHandler as LocalMtRedirectHandler
from backend.local_mt import _validate_https_download_url as local_mt_validate_url
from backend.runtime_manager import (
    MAX_WHEEL_DOWNLOAD_BYTES,
    CudaRuntimeManager,
    _exceeds_content_length,
    _is_safe_zip_member,
    _read_capped_bytes,
)
from backend.runtime_manager import _SafeHttpsRedirectHandler as RuntimeRedirectHandler
from backend.runtime_manager import _validate_https_download_url as runtime_validate_url
from backend.server import (
    _is_loopback_host_header,
    _parse_byte_range,
    _url_origin_tuple,
    create_server,
)
from backend.translator import SubtitleTranslator, TranslatorConfig

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _raw_http(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=10.0)
    try:
        hdrs = dict(headers or {})
        conn.putrequest(method, path, skip_host=("Host" in hdrs))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if body is not None and "Content-Length" not in hdrs:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class _FakeResponse:
    def __init__(
        self, data: bytes, *, headers: dict[str, str] | None = None, url: str = ""
    ) -> None:
        self._buf = io.BytesIO(data)
        self.headers = headers or {}
        self._url = url

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._buf.close()


def test_server_rejects_dns_rebinding_host_and_cross_origin_csrf(tmp_path: Path) -> None:
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
    )
    server.start_in_thread()
    try:
        # 1) Non-loopback Host header (DNS rebinding) -> 403 across GET / OPTIONS / POST
        for method, path in (
            ("GET", "/api/health"),
            ("OPTIONS", "/api/settings"),
            ("POST", "/api/settings"),
        ):
            st, _, _ = _raw_http(
                server.host,
                server.port,
                method,
                path,
                headers={"Host": "evil.example:8765", "Content-Type": "application/json"},
                body=b"{}" if method == "POST" else None,
            )
            assert st == 403, f"Expected 403 for Host rebinding on {method} {path}, got {st}"

        # 2) Non-loopback / null Origin -> 403 on mutations and /api/* GETs
        for bad_origin in ("https://evil.example", "http://localhost.evil.com", "null"):
            st_post, _, _ = _raw_http(
                server.host,
                server.port,
                "POST",
                "/api/settings",
                headers={"Origin": bad_origin, "Content-Type": "text/plain"},
                body=b'{"asr_model":"tiny.en"}',
            )
            assert st_post == 403
            st_get, _, _ = _raw_http(
                server.host,
                server.port,
                "GET",
                "/api/settings",
                headers={"Origin": bad_origin},
            )
            assert st_get == 403

        # 3) Loopback Origin + non-JSON Content-Type on non-empty mutation -> 415
        loop_origin = f"http://127.0.0.1:{server.port}"
        st_415, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Origin": loop_origin, "Content-Type": "text/plain"},
            body=b'{"asr_model":"tiny.en"}',
        )
        assert st_415 == 415

        # 4) Loopback Origin + application/json -> 200 with CORS header
        st_ok, hdrs_ok, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Origin": loop_origin, "Content-Type": "application/json"},
            body=b'{"asr_model":"tiny.en"}',
        )
        assert st_ok == 200
        assert hdrs_ok.get("access-control-allow-origin") == loop_origin
    finally:
        server.shutdown()


def test_translator_test_never_leaks_saved_api_key_to_foreign_origin(tmp_path: Path) -> None:
    seen_calls: list[tuple[str, dict[str, str]]] = []
    secret = "sk-deepseek-saved-secret-9911"

    def _stub_http(req: urllib.request.Request, _timeout: float) -> tuple[int, bytes]:
        seen_calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}))
        return 200, json.dumps({"choices": [{"message": {"content": "测试译文"}}]}).encode("utf-8")

    translator = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_stub_http)
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
        translator=translator,
    )
    server.start_in_thread()
    try:
        st, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "translator_mode": "openai",
                    "api_base": "https://api.deepseek.com/v1",
                    "api_model": "deepseek-chat",
                    "api_key": secret,
                    "fallback_to_free": False,
                }
            ).encode("utf-8"),
        )
        assert st == 200

        # Same saved origin -> inherits saved key
        seen_calls.clear()
        st_same, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/translator/test",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "translator_mode": "openai",
                    "api_base": "https://api.deepseek.com/v1",
                    "api_model": "deepseek-chat",
                    "fallback_to_free": False,
                }
            ).encode("utf-8"),
        )
        assert st_same == 200
        assert len(seen_calls) == 1
        assert seen_calls[0][1].get("authorization") == f"Bearer {secret}"

        # Foreign cloud host -> MUST NOT inherit saved key or contact foreign host
        seen_calls.clear()
        st_foreign, _, raw_foreign = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/translator/test",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "translator_mode": "openai",
                    "api_base": "https://attacker.example/v1",
                    "api_model": "evil-model",
                    "fallback_to_free": False,
                }
            ).encode("utf-8"),
        )
        assert st_foreign == 400
        assert seen_calls == []
        assert secret.encode("utf-8") not in raw_foreign

        # Localhost target -> allowed without key, NEVER sends saved key
        seen_calls.clear()
        st_local, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/translator/test",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "translator_mode": "openai",
                    "api_base": "http://127.0.0.1:18181/v1",
                    "api_model": "HY-MT1.5-1.8B",
                    "fallback_to_free": False,
                }
            ).encode("utf-8"),
        )
        assert st_local == 200
        assert len(seen_calls) == 1
        assert "authorization" not in seen_calls[0][1]
    finally:
        server.shutdown()


def test_runtime_manager_blocks_ssrf_redirects_zip_slip_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
    )
    server.start_in_thread()
    try:
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "http://93.184.216.34/cublas.whl",
            "https://127.0.0.1/cublas.whl",
            "https://169.254.169.254/latest/meta-data/",
            "https://[64:ff9b::7f00:1]/cublas.whl",
        ):
            st, _, _ = _raw_http(
                server.host,
                server.port,
                "POST",
                "/api/runtime/install-cuda",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"wheel_url": bad_url, "sync": True}).encode("utf-8"),
            )
            assert st == 400, f"Expected 400 for unsafe wheel_url={bad_url}, got {st}"
    finally:
        server.shutdown()

    # Redirect handler refuses non-https and private/SSRF redirect hops
    req = urllib.request.Request("https://93.184.216.34/start.whl")
    for redir_cls in (RuntimeRedirectHandler, LocalMtRedirectHandler):
        handler = redir_cls()
        for bad_hop in (
            "file:///C:/Windows/win.ini",
            "http://93.184.216.34/downgrade.whl",
            "https://127.0.0.1/internal.whl",
            "https://169.254.169.254/latest/",
        ):
            with pytest.raises(InputError):
                handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, bad_hop)

    assert runtime_validate_url("https://93.184.216.34/ok.whl").startswith("https://")

    # _read_capped_bytes rejects declared Content-Length and actual stream overflow
    with pytest.raises(ValueError, match="Content-Length"):
        _read_capped_bytes(_FakeResponse(b"ok", headers={"Content-Length": "999"}), 64, "JSON")
    with pytest.raises(ValueError, match="byte cap"):
        _read_capped_bytes(_FakeResponse(b"x" * 100), 64, "JSON")

    # Wheel download cap enforced + cleans temp file
    monkeypatch.setattr(runtime_mod, "MAX_WHEEL_DOWNLOAD_BYTES", 64)
    mgr = CudaRuntimeManager(
        data_dir=tmp_path / "cuda_cap",
        url_opener=lambda _r, _t: _FakeResponse(b"A" * 128, url="https://93.184.216.34/a.whl"),
    )
    res_cap = mgr.start_install(wheel_url="https://93.184.216.34/a.whl", sync=True)
    assert res_cap["ok"] is False
    assert not (mgr.runtime_dir / "_nvidia_cublas_cu12.whl.tmp").exists()

    # Zip-slip rejected
    slip_whl = tmp_path / "slip.whl"
    with zipfile.ZipFile(slip_whl, "w") as zf:
        zf.writestr("../cublas64_12.dll", b"bad")
        zf.writestr("cublasLt64_12.dll", b"ok")
    with pytest.raises(RuntimeError, match="不安全路径"):
        mgr._extract_dlls_from_wheel(slip_whl)

    # Zip-bomb decompressed cap rejected
    monkeypatch.setattr(runtime_mod, "MAX_EXTRACTED_DLL_BYTES", 32)
    bomb_whl = tmp_path / "bomb.whl"
    with zipfile.ZipFile(bomb_whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("nvidia/cublas/bin/cublas64_12.dll", b"Z" * 128)
        zf.writestr("nvidia/cublas/bin/cublasLt64_12.dll", b"Z" * 128)
    with pytest.raises(RuntimeError, match="安全上限"):
        mgr._extract_dlls_from_wheel(bomb_whl)
    assert not list(mgr.runtime_dir.glob("*.tmp"))


def test_atlas_bridge_and_server_enforce_fs_safety_and_lf_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
    )
    server.start_in_thread()
    try:
        # Seed one finalized segment via mock stream? Or directly inject into pipeline segments
        seg = LiveSegment(
            id=1,
            start_ms=0,
            end_ms=2000,
            en="Hello world.",
            zh="你好世界。",
            is_final=True,
            latency_ms=10,
        )
        server.ctx.pipeline._segments.append(seg)

        # 1) NUL.srt export -> HTTP 400 (never silently succeeds!)
        st_nul, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/export-file",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"format": "srt", "output_path": str(tmp_path / "NUL.srt")}).encode(),
        )
        assert st_nul == 400

        # 2) output_dir=<existing regular file> -> HTTP 400 (never HTTP 500!)
        reg_file = tmp_path / "regular_file.txt"
        reg_file.write_text("x", encoding="utf-8", newline="\n")
        st_dir, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/export-file",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"format": "srt", "output_dir": str(reg_file)}).encode(),
        )
        assert st_dir == 400

        # 3) export-atlas CON.html -> HTTP 400 and leaves ZERO sidecar .vtt/.html
        st_con, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/export-atlas",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"output_path": str(tmp_path / "CON.html")}).encode(),
        )
        assert st_con == 400
        assert not list(tmp_path.glob("*.vtt"))

        # 4) /api/atlas/build file:/// -> HTTP 400 Unsupported URI scheme
        st_uri, _, raw_uri = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/atlas/build",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"input_target": "file:///C:/secret.vtt"}).encode(),
        )
        assert st_uri == 400
        assert "Unsupported URI scheme" in raw_uri.decode("utf-8")

        # 5) /api/atlas/build valid VTT -> CON/out.html -> HTTP 400 (never HTTP 500!)
        vtt = tmp_path / "sample.vtt"
        vtt.write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello\n", encoding="utf-8", newline="\n"
        )
        st_build_con, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/atlas/build",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {"input_target": str(vtt), "output_path": str(tmp_path / "CON" / "out.html")}
            ).encode(),
        )
        assert st_build_con == 400
    finally:
        server.shutdown()

    # 6) LF-only (0 CRLF) verified across all desktop file writers
    lf_dir = tmp_path / "lf_check"
    lf_dir.mkdir()
    segs = [
        LiveSegment(
            id=1,
            start_ms=0,
            end_ms=2000,
            en="Line one.",
            zh="第一行。",
            is_final=True,
            latency_ms=5,
        )
    ]
    vtt_p = write_bilingual_vtt(segs, lf_dir / "a.vtt")
    srt_p = write_bilingual_srt(segs, lf_dir / "a.srt")
    md_p = write_bilingual_markdown(segs, lf_dir / "a.md", title="LF Check")
    recent = RecentAtlasStore(data_dir=lf_dir / "recent")
    recent.record(
        {
            "title": "T",
            "html_path": str(lf_dir / "book.html"),
            "cues": 1,
            "chapters": 1,
            "is_bilingual": True,
        }
    )
    settings_store = SettingsStore(data_dir=lf_dir / "settings")
    settings_store.update({"asr_model": "tiny.en"})

    monkeypatch.setattr("app_main.default_data_dir", lambda: lf_dir / "crash")
    crash_p = _write_crash_log(RuntimeError("boom"))
    assert crash_p is not None and crash_p.is_file()

    for path in (vtt_p, srt_p, md_p, recent.path, settings_store.path, crash_p):
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path.name}"
        assert b"\n" in raw, f"Expected LF newline in {path.name}"


def test_local_mt_ssrf_zip_caps_vulkan_cpu_fallback_and_job_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_url in (
        "file:///C:/Windows/win.ini",
        "http://93.184.216.34/llama.zip",
        "https://127.0.0.1/llama.zip",
        "https://[64:ff9b::7f00:1]/llama.zip",
    ):
        with pytest.raises(InputError):
            local_mt_validate_url(bad_url)

    mgr = LocalMTManager(
        data_dir=tmp_path / "lmt",
        url_opener=lambda _r, _t: _FakeResponse(b"B" * 200, url="https://93.184.216.34/a.bin"),
    )
    dst = tmp_path / "lmt" / "out.bin"
    with pytest.raises(ValueError, match="byte cap"):
        mgr._download_file(
            "https://93.184.216.34/a.bin",
            dst,
            pct_start=0.0,
            pct_end=1.0,
            label="Test",
            max_bytes=64,
        )
    assert not dst.exists()
    assert not dst.with_suffix(".bin.tmp").exists()

    # Zip-slip & zip-bomb cap in _extract_server_zip
    slip_zip = tmp_path / "slip_server.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../llama-server.exe", b"MZ")
    with pytest.raises(RuntimeError, match="不安全路径"):
        mgr._extract_server_zip(slip_zip)

    monkeypatch.setattr(local_mt_mod, "MAX_EXTRACTED_SERVER_BYTES", 32)
    bomb_zip = tmp_path / "bomb_server.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("llama-server.exe", b"Z" * 128)
    with pytest.raises(RuntimeError, match="安全上限"):
        mgr._extract_server_zip(bomb_zip)

    # Vulkan -> CPU automatic fallback in _launch_server
    mgr.server_dir.mkdir(parents=True, exist_ok=True)
    mgr.model_path.parent.mkdir(parents=True, exist_ok=True)
    mgr.server_exe.write_bytes(b"exe")
    mgr.model_path.write_bytes(b"gguf")
    mgr._gpu_backend = "vulkan"

    attempts: list[int] = []

    def _fake_spawn(*, gpu_layers: int) -> tuple[bool, str]:
        attempts.append(gpu_layers)
        if gpu_layers == -1:
            return False, "vulkan device init failed"
        return True, ""

    monkeypatch.setattr(mgr, "_spawn_and_wait", _fake_spawn)
    monkeypatch.setattr(mgr, "is_installed", lambda: True)
    monkeypatch.setattr(mgr, "is_running", lambda: False)
    mgr._launch_server()
    assert attempts == [-1, 0]
    assert mgr._gpu_backend == "cpu"
    mgr.stop()

    # Win32 KILL_ON_JOB_CLOSE reaps real child process immediately on handle close
    if os.name == "nt":
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            job = _attach_kill_on_close_job(proc)
            assert job is not None
            assert proc.poll() is None
            _close_job_handle(job)
            assert proc.wait(timeout=5.0) is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)


def test_open_in_browser_rejects_spoofed_localhost_and_dangerous_schemes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("app_main.webbrowser.open", lambda url: opened.append(url) or True)

    local_exe = tmp_path / "calc.exe"
    local_exe.write_bytes(b"MZ")
    local_txt = tmp_path / "notes.txt"
    local_txt.write_text("hi", encoding="utf-8", newline="\n")

    bridge = DesktopBridge("http://127.0.0.1:8765")
    for bad in (
        "",
        "http://localhost.evil.com/phish",
        "http://127.0.0.1.evil.com/phish",
        "http://example.com/plain",
        "http://user:pass@127.0.0.1:8765/",
        "http://@127.0.0.1:8765/",
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "https://example.com/\nnewline",
        r"\\attacker-smb\share\evil.html",
        "//attacker-smb/share/evil.html",
        str(local_exe),
        str(local_txt),
        str(tmp_path),
    ):
        res = bridge.open_in_browser(bad)
        assert res["ok"] is False, f"Expected open_in_browser to reject {bad!r}, got {res}"
    assert opened == []

    local_html = tmp_path / "book.html"
    local_html.write_text("<html></html>", encoding="utf-8", newline="\n")
    for good in (
        "https://github.com/vvvvv-droid/clip-atlas",
        "http://127.0.0.1:8765/",
        "http://localhost:8765/overlay",
        "/api/atlas/preview/abc",
        str(local_html),
    ):
        res = bridge.open_in_browser(good)
        assert res["ok"] is True, f"Expected open_in_browser to allow {good!r}, got {res}"
    assert len(opened) == 5

    # Verify deferred CUDA marker uses LF-compatible write cleanly
    marker = tmp_path / CUDA_PENDING_REMOVE_MARKER
    marker.write_text("1", encoding="utf-8", newline="\n")
    assert b"\r\n" not in marker.read_bytes()


def test_server_security_hardening_ranges_head_and_malformed_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Unit checks for Host / Origin / Range parsers
    assert _is_loopback_host_header("") is True
    assert _is_loopback_host_header("127.0.0.1:8765") is True
    for bad_host in ("@127.0.0.1", "127.0.0.1?", "127.0.0.1#", "127.0.0.1/x", "evil.test"):
        assert _is_loopback_host_header(bad_host) is False

    assert _url_origin_tuple("ftp://api.deepseek.com/v1") is None
    assert _url_origin_tuple("https://") is None
    assert _url_origin_tuple("https://evil@api.deepseek.com/v1") is None
    assert _url_origin_tuple("https://@api.deepseek.com/v1") is None
    assert _url_origin_tuple("https://api.deepseek.com/v1") == ("https", "api.deepseek.com", 443)

    assert _parse_byte_range("bytes=-10", 100) == (90, 99)
    assert _parse_byte_range("bytes=-0", 100) is None
    assert _parse_byte_range("bytes=10-", 100) == (10, 99)
    assert _parse_byte_range("bytes=10-20", 100) == (10, 20)
    assert _parse_byte_range("bytes=-", 100) is None
    assert _parse_byte_range("bytes=100-", 100) is None
    assert _parse_byte_range("bytes=50-10", 100) is None
    assert _parse_byte_range("bytes=0-1", 0) is None

    ui_dir = tmp_path / "ui"
    ui_dir.mkdir()
    (ui_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8", newline="\n")
    (ui_dir / "raw.bin123").write_bytes(b"\x00\x01\x02\x03")

    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=ui_dir,
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
    )
    server.start_in_thread()
    try:
        # 2) Sec-Fetch-Site: cross-site rejected on /api/* GET & POST, ok=False on error payloads
        st_sfs_get, _, raw_sfs_get = _raw_http(
            server.host,
            server.port,
            "GET",
            "/api/settings",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert st_sfs_get == 403 and json.loads(raw_sfs_get)["ok"] is False

        st_sfs_post, _, raw_sfs_post = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
            body=b'{"asr_model":"tiny.en"}',
        )
        assert st_sfs_post == 403 and json.loads(raw_sfs_post)["ok"] is False

        # Cross-origin 403 payload explicitly has ok=False
        st_co, _, raw_co = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
            body=b'{"asr_model":"tiny.en"}',
        )
        assert st_co == 403 and json.loads(raw_co)["ok"] is False

        # 3) 415 MUST NOT mutate server state (kills M054!) + ok=False
        loop_origin = f"http://127.0.0.1:{server.port}"
        st_415, _, raw_415 = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Origin": loop_origin, "Content-Type": "text/plain"},
            body=b'{"asr_model":"tiny.en"}',
        )
        assert st_415 == 415 and json.loads(raw_415)["ok"] is False
        assert server.ctx.settings_store.get().asr_model != "tiny.en"

        # Valid POST /api/settings returns ok=True; invalid JSON returns 400 ok=False
        st_set, _, raw_set = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Content-Type": "application/json"},
            body=b'{"translator_mode":"passthrough"}',
        )
        assert st_set == 200 and json.loads(raw_set)["ok"] is True

        st_bad_json, _, raw_bad_json = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/settings",
            headers={"Content-Type": "application/json"},
            body=b"{not-json",
        )
        assert st_bad_json == 400 and json.loads(raw_bad_json)["ok"] is False

        # Empty-body POST (Content-Length: 0) succeeds cleanly
        st_empty, _, raw_empty = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/clear",
            headers={"Content-Length": "0"},
            body=b"",
        )
        assert st_empty == 200 and json.loads(raw_empty)["ok"] is True

        # 4) Seed segment: idempotent star, toggle star, empty PATCH -> 400, malformed types -> 400
        server.ctx.pipeline._segments.append(
            LiveSegment(
                id=1, start_ms=0, end_ms=1000, en="Hello", zh="你好", is_final=True, latency_ms=5
            )
        )
        for _ in range(2):
            st_s, _, raw_s = _raw_http(
                server.host,
                server.port,
                "POST",
                "/api/live/star",
                headers={"Content-Type": "application/json"},
                body=b'{"id":1,"starred":true}',
            )
            assert st_s == 200 and json.loads(raw_s)["segment"]["starred"] is True

        st_uns, _, raw_uns = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/star",
            headers={"Content-Type": "application/json"},
            body=b'{"id":1,"starred":false}',
        )
        assert st_uns == 200 and json.loads(raw_uns)["segment"]["starred"] is False

        st_tog, _, raw_tog = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/star",
            headers={"Content-Type": "application/json"},
            body=b'{"id":1}',
        )
        assert st_tog == 200 and json.loads(raw_tog)["segment"]["starred"] is True

        st_empty_patch, _, _ = _raw_http(
            server.host,
            server.port,
            "PATCH",
            "/api/live/segments/1",
            headers={"Content-Type": "application/json"},
            body=b"{}",
        )
        assert st_empty_patch == 400

        st_zh_patch, _, raw_zh_patch = _raw_http(
            server.host,
            server.port,
            "PATCH",
            "/api/live/segments/1",
            headers={"Content-Type": "application/json"},
            body=b'{"zh":"\xe6\x96\xb0\xe8\xaf\x91\xe6\x96\x87"}',
        )
        assert st_zh_patch == 200 and json.loads(raw_zh_patch)["segment"]["zh"] == "新译文"

        # Malformed JSON field types MUST return HTTP 400 (never 500!)
        for route, bad_payload in (
            ("/api/live/star", {"id": None}),
            ("/api/live/star", {"id": True}),
            ("/api/live/edit", {"id": []}),
            ("/api/live/start", {"playback_rate": "nan"}),
            ("/api/live/start", {"mock_interval_ms": True}),
            ("/api/live/retranslate", {"segment_ids": [None]}),
            ("/api/live/retranslate", {"segment_ids": "bad"}),
            ("/api/live/export-file", {"title": 123}),
            ("/api/live/export-atlas", {"title": 123}),
            ("/api/atlas/build", {"input_target": "x.vtt", "title": 123}),
            ("/api/atlas/build", {"input_target": "x.vtt", "episode": []}),
        ):
            st_bad, _, _ = _raw_http(
                server.host,
                server.port,
                "POST",
                route,
                headers={"Content-Type": "application/json"},
                body=json.dumps(bad_payload).encode("utf-8"),
            )
            assert st_bad == 400, f"Expected 400 for {route} {bad_payload!r}, got {st_bad}"

        # Retranslate in passthrough mode returns HTTP 400
        st_ret, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/retranslate",
            headers={"Content-Type": "application/json"},
            body=b"{}",
        )
        assert st_ret == 400

        # 5) HEAD, MIME fallback, charset guard, NUL byte 403, unknown preview 404
        st_nul_ui, _, _ = _raw_http(server.host, server.port, "GET", "/static/foo%00bar")
        assert st_nul_ui == 403

        st_html_ui, hdrs_html, _ = _raw_http(server.host, server.port, "GET", "/static/index.html")
        assert st_html_ui == 200 and "charset=utf-8" in hdrs_html.get("content-type", "")

        st_bin_ui, hdrs_bin, _ = _raw_http(server.host, server.port, "GET", "/static/raw.bin123")
        assert st_bin_ui == 200 and "charset=" not in hdrs_bin.get("content-type", "")

        st_404_prev, _, _ = _raw_http(
            server.host, server.port, "GET", "/api/atlas/preview/missing-tok"
        )
        assert st_404_prev == 404

        media_file = tmp_path / "clip.bin123"
        media_file.write_bytes(b"0123456789ABCDEF")
        html_file = tmp_path / "p.html"
        html_file.write_text("<html></html>", encoding="utf-8", newline="\n")
        tok = server.ctx.registry.register(html_file, media_file)

        st_head, hdrs_head, body_head = _raw_http(
            server.host, server.port, "HEAD", f"/api/atlas/media/{tok}"
        )
        assert st_head == 200 and body_head == b""
        assert hdrs_head.get("content-type") == "application/octet-stream"
        assert hdrs_head.get("content-length") == "16"

        st_h_sse, hdrs_h_sse, body_h_sse = _raw_http(
            server.host, server.port, "HEAD", "/api/live/stream"
        )
        assert st_h_sse == 200 and body_h_sse == b""
        assert "text/event-stream" in hdrs_h_sse.get("content-type", "")

        # 6) Verify route argument forwarding & default flags (devices, install-cuda, local-mt, atlas/build, export-atlas)
        seen_devices_refresh: list[bool] = []
        monkeypatch.setattr(
            server_mod,
            "list_audio_devices",
            lambda force_refresh=False: (
                seen_devices_refresh.append(force_refresh),
                ([], None, True, ""),
            )[1],
        )
        st_dev, _, _ = _raw_http(server.host, server.port, "GET", "/api/devices")
        assert st_dev == 200 and seen_devices_refresh == [False]

        cuda_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server.ctx.runtime_manager,
            "start_install",
            lambda **kw: (cuda_calls.append(kw), {"ok": False, "error": "nope"})[1],
        )
        st_cuda_fail, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/runtime/install-cuda",
            headers={"Content-Type": "application/json"},
            body=b"{}",
        )
        assert st_cuda_fail == 400 and cuda_calls == [
            {"wheel_url": None, "local_wheel_path": None, "sync": False}
        ]

        lmt_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server.ctx.local_mt,
            "start_install",
            lambda **kw: (lmt_calls.append(kw), {"ok": True, "status": {}})[1],
        )
        st_lmt, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/translator/local-mt/install",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"local_server_zip": "s.zip", "local_model_path": "m.gguf"}).encode(),
        )
        assert st_lmt == 200
        assert lmt_calls[-1]["local_server_zip"] == "s.zip"
        assert lmt_calls[-1]["local_model_path"] == "m.gguf"

        exp_atlas_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server_mod,
            "export_live_session_to_atlas",
            lambda **kw: (exp_atlas_calls.append(kw), {"ok": True})[1],
        )
        st_ea, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/live/export-atlas",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"media_path": str(media_file)}).encode(),
        )
        assert st_ea == 200 and exp_atlas_calls[-1]["media_path"] == media_file

        build_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server_mod,
            "build_atlas_from_input",
            lambda **kw: (build_calls.append(kw), {"ok": True})[1],
        )
        st_bld, _, _ = _raw_http(
            server.host,
            server.port,
            "POST",
            "/api/atlas/build",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"input_target": "sample.vtt"}).encode(),
        )
        assert (
            st_bld == 200
            and build_calls[-1]["download"] is False
            and build_calls[-1]["rss"] is False
        )
    finally:
        server.shutdown()


def test_atlas_bridge_recent_token_stability_secret_abort_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Timestamps >= 1 hour & stem slugification
    assert _format_vtt_ts(3_661_234) == "01:01:01.234"
    assert _format_short_ts(3_661_000) == "01:01:01"
    assert _format_short_ts(125_000) == "02:05"
    assert _slugify_stem("   ", "fallback") == "fallback"
    assert _slugify_stem("Hello World!", "fb") == "Hello_World"

    # 2) Mono-language cues, blank filtering, VTT 250ms floor, SRT numbering, Markdown starred_only default
    segs = [
        LiveSegment(
            id=1,
            start_ms=0,
            end_ms=50,
            en="Only English",
            zh="",
            is_final=True,
            latency_ms=1,
            starred=True,
        ),
        LiveSegment(
            id=2,
            start_ms=500,
            end_ms=1200,
            en="",
            zh="仅中文",
            is_final=True,
            latency_ms=1,
            starred=True,
        ),
        LiveSegment(
            id=3, start_ms=1300, end_ms=2000, en="   ", zh="  ", is_final=True, latency_ms=1
        ),
        LiveSegment(
            id=4,
            start_ms=2100,
            end_ms=3000,
            en="Both EN",
            zh="双语中文",
            is_final=True,
            latency_ms=1,
            starred=True,
        ),
    ]
    vtt_p = write_bilingual_vtt(segs, tmp_path / "mono.vtt")
    vtt_txt = vtt_p.read_text(encoding="utf-8")
    assert "00:00:00.000 --> 00:00:00.250\nOnly English\n\n" in vtt_txt
    assert "仅中文\n\n" in vtt_txt
    assert "双语中文\nBoth EN\n" in vtt_txt

    srt_p = write_bilingual_srt(segs, tmp_path / "mono.srt")
    srt_txt = srt_p.read_text(encoding="utf-8")
    assert srt_txt.startswith("1\n00:00:00,000 --> 00:00:00,250\nOnly English\n\n2\n")
    assert "仅中文" in srt_txt and "双语中文\nBoth EN" in srt_txt

    md_p = write_bilingual_markdown(segs, tmp_path / "mono.md", title="Mono Note")
    md_txt = md_p.read_text(encoding="utf-8")
    assert "完整双语笔记" in md_txt
    assert "- **`[00:00]`** Only English" in md_txt
    assert "- **`[00:00]`** 仅中文" in md_txt
    assert "- **`[00:02]`** 双语中文\n  > Both EN" in md_txt

    # 3) export_live_session_to_file validation, custom output_path & positive secret-leak abort
    with pytest.raises(ValueError, match="不支持的导出格式"):
        export_live_session_to_file(segments=segs, fmt="pdf", default_out_dir=tmp_path)
    with pytest.raises(ValueError, match="可导出的实时字幕"):
        export_live_session_to_file(segments=[], fmt="srt", default_out_dir=tmp_path)

    custom_srt = tmp_path / "explicit_name.srt"
    res_f = export_live_session_to_file(
        segments=[segs[0]], fmt="srt", output_path=str(custom_srt), default_out_dir=tmp_path
    )
    assert (
        res_f["ok"] is True and Path(res_f["path"]) == custom_srt.resolve() and custom_srt.is_file()
    )

    leaked_secret = "sk-super-secret-leak-9999"
    leaked_seg = LiveSegment(
        id=9,
        start_ms=0,
        end_ms=1000,
        en=f"key={leaked_secret}",
        zh="泄露测试",
        is_final=True,
        latency_ms=1,
    )
    leak_srt = tmp_path / "leak.srt"
    with pytest.raises(RuntimeError, match="敏感 API Key"):
        export_live_session_to_file(
            segments=[leaked_seg],
            fmt="srt",
            output_path=str(leak_srt),
            secret_to_guard=leaked_secret,
        )
    assert not leak_srt.exists()

    # Nonexistent file passes _assert_no_secret_leak cleanly
    _assert_no_secret_leak(tmp_path / "missing.txt", leaked_secret)

    # export_live_session_to_atlas MUST abort AND delete sidecar .vtt when secret leaks!
    leak_html = tmp_path / "leak_atlas.html"
    reg = PreviewRegistry()
    with pytest.raises(RuntimeError, match="敏感 API Key"):
        export_live_session_to_atlas(
            segments=[leaked_seg],
            output_path=str(leak_html),
            registry=reg,
            secret_to_guard=leaked_secret,
        )
    assert not leak_html.exists()
    assert not leak_html.with_suffix(".vtt").exists()

    # export_live_session_to_atlas media_url None vs non-None + exact 300ms starred match
    out_atlas_dir = tmp_path / "atlas_out"
    res_no_media = export_live_session_to_atlas(
        segments=[segs[3]], default_out_dir=out_atlas_dir, registry=reg
    )
    assert res_no_media["media_url"] is None
    wav_media = tmp_path / "clip.wav"
    with wave.open(str(wav_media), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes((np.zeros(1600, dtype=np.int16)).tobytes())
    res_with_media = export_live_session_to_atlas(
        segments=[segs[3]], media_path=wav_media, default_out_dir=out_atlas_dir, registry=reg
    )
    assert res_with_media["media_url"] is not None

    # 4) RecentAtlasStore reload, UTF-8 persistence, nested dir & post-restart token stability (Bug #5 + M121)
    nested_data = tmp_path / "deep" / "nested" / "store"
    book_html = tmp_path / "book.html"
    book_html.write_text("<html>book</html>", encoding="utf-8", newline="\n")
    media_archive = tmp_path / "book_media"
    media_archive.mkdir()
    (media_archive / "clip.mp4").write_bytes(b"mp4")

    store1 = RecentAtlasStore(data_dir=nested_data)
    store1.record(
        {
            "title": "中文目录书",
            "html_path": str(book_html),
            "preview_url": "/api/atlas/preview/old-dead-token",
            "media_url": "/api/atlas/media/old-dead-token",
            "cues": 3,
            "chapters": 0,
            "is_bilingual": True,
            "size_bytes": 17,
        }
    )
    assert "中文目录书" in store1.path.read_text(encoding="utf-8")

    # Simulate restart with fresh RecentAtlasStore & fresh PreviewRegistry
    store2 = RecentAtlasStore(data_dir=nested_data)
    fresh_reg = PreviewRegistry(max_entries=8)
    first_list = store2.list_items(fresh_reg)
    assert len(first_list) == 1
    assert first_list[0]["chapters"] == 0
    assert first_list[0]["preview_url"] != "/api/atlas/preview/old-dead-token"
    new_tok = first_list[0]["preview_url"].removeprefix("/api/atlas/preview/")
    assert first_list[0]["media_url"] == f"/api/atlas/media/{new_tok}"
    assert fresh_reg.get_html(new_tok) == book_html.resolve()
    assert fresh_reg.get_media(new_tok) == (media_archive / "clip.mp4").resolve()

    # Repeated calls MUST reuse the exact same token (zero registry overflow!)
    for _ in range(12):
        again = store2.list_items(fresh_reg)
        assert again[0]["preview_url"] == first_list[0]["preview_url"]
        assert again[0]["media_url"] == first_list[0]["media_url"]
    assert len(fresh_reg._entries) == 1

    # 5) _auto_detect_sibling_subtitles & build_atlas_from_input option forwarding / out-dir isolation
    assert _auto_detect_sibling_subtitles(tmp_path / "nope.mp4") == []
    vid = tmp_path / "lecture.mp4"
    vid.write_bytes(b"mp4")
    sib_sub = tmp_path / "lecture.en.vtt"
    sib_sub.write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHi\n", encoding="utf-8", newline="\n"
    )
    assert _auto_detect_sibling_subtitles(vid) == [sib_sub.resolve()]

    captured_opts: list[Any] = []

    class _FakeDoc:
        title = "Fake"
        doc_id = "d1"
        cues: list[Any] = []
        chapters: list[Any] = []
        is_bilingual = False

    def _fake_pipeline(opts: Any) -> _FakeDoc:
        captured_opts.append(opts)
        opts.output_path.write_text("<html>ok</html>", encoding="utf-8", newline="\n")
        return _FakeDoc()

    monkeypatch.setattr(atlas_mod, "resolve_binary", lambda _name: None)
    monkeypatch.setattr(atlas_mod, "run_build_pipeline", _fake_pipeline)
    iso_out = tmp_path / "isolated_out"
    built = build_atlas_from_input(
        input_target=str(vid),
        title="Custom Title",
        default_out_dir=iso_out,
        registry=reg,
    )
    assert Path(built["html_path"]).parent == iso_out.resolve()
    assert "Custom_Title" in Path(built["html_path"]).name
    opts = captured_opts[-1]
    assert opts.subtitle_paths == [sib_sub.resolve()]
    assert opts.rss_url is None and opts.ffmpeg_bin == "ffmpeg"
    assert opts.ffprobe_bin == "ffprobe" and opts.ytdlp_bin == "yt-dlp"


def test_runtime_manager_caps_sha256_symlink_local_missing_and_deferred_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MAX_WHEEL_DOWNLOAD_BYTES == 512 * 1024 * 1024
    assert _exceeds_content_length(None, 64) is False
    assert _exceeds_content_length(object(), 64) is False
    assert _exceeds_content_length({"Content-Length": "50"}, 64) is False
    assert _exceeds_content_length({"Content-Length": "64"}, 64) is False
    assert _exceeds_content_length({"Content-Length": "65"}, 64) is True

    # Exact cap boundary == limit allowed; multi-chunk capped read stops at limit + 1
    assert _read_capped_bytes(_FakeResponse(b"x" * 64), 64, "JSON") == b"x" * 64
    read_sizes: list[int] = []

    class _RecordingResp:
        headers: dict[str, str] = {}

        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self, amt: int = -1) -> bytes:
            read_sizes.append(amt)
            return self._buf.read(min(amt, 10) if amt > 0 else amt)

    assert _read_capped_bytes(_RecordingResp(b"y" * 20), 20, "JSON") == b"y" * 20
    assert read_sizes[0] == 21 and read_sizes[1] == 11

    assert _is_safe_zip_member("C:") is False
    assert _is_safe_zip_member("/abs/file.dll") is False
    assert _is_safe_zip_member("nvidia/cublas/bin/cublas64_12.dll") is True

    # Build a REAL valid wheel ZIP with both DLLs
    valid_whl_buf = io.BytesIO()
    with zipfile.ZipFile(valid_whl_buf, "w") as zf:
        zf.writestr("nvidia/cublas/bin/cublas64_12.dll", b"MZ" + b"1" * 62)
        zf.writestr("nvidia/cublas/bin/cublasLt64_12.dll", b"MZ" + b"2" * 62)
    valid_whl_bytes = valid_whl_buf.getvalue()
    valid_sha256 = hashlib.sha256(valid_whl_bytes).hexdigest()

    # 1) Zip symlink entry rejected!
    sym_whl = tmp_path / "sym.whl"
    with zipfile.ZipFile(sym_whl, "w") as zf:
        zi = zipfile.ZipInfo("nvidia/cublas/bin/cublas64_12.dll")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "C:/Windows/win.ini")
        zf.writestr("nvidia/cublas/bin/cublasLt64_12.dll", b"MZ")
    mgr_sym = CudaRuntimeManager(data_dir=tmp_path / "sym_data")
    with pytest.raises(RuntimeError, match="符号链接"):
        mgr_sym._extract_dlls_from_wheel(sym_whl)

    # 2) Nonexistent local_wheel_path raises FileNotFoundError (never silently downloads PyPI!)
    with pytest.raises(FileNotFoundError):
        mgr_sym.start_install(local_wheel_path=str(tmp_path / "does_not_exist.whl"), sync=True)

    # 3) Valid ZIP exceeding streaming cap MUST fail with "byte cap" (kills M186 + M149 + M187!)
    events_cap: list[dict[str, Any]] = []

    class _Broadcaster:
        def publish(self, ev: dict[str, Any]) -> None:
            events_cap.append(ev)

    monkeypatch.setattr(runtime_mod, "MAX_WHEEL_DOWNLOAD_BYTES", len(valid_whl_bytes) - 10)
    mgr_cap = CudaRuntimeManager(
        data_dir=tmp_path / "cap_valid",
        broadcaster=_Broadcaster(),
        url_opener=lambda _r, _t: _FakeResponse(valid_whl_bytes, url="https://93.184.216.34/a.whl"),
    )
    res_cap = mgr_cap.start_install(wheel_url="https://93.184.216.34/a.whl", sync=True)
    assert res_cap["ok"] is False and "byte cap" in res_cap["message"]
    assert any(ev["stage"] == "error" and ev["percent"] == 0 for ev in events_cap)

    # Declared Content-Length exceeding cap rejected before reading
    mgr_hdr_cap = CudaRuntimeManager(
        data_dir=tmp_path / "cap_hdr",
        url_opener=lambda _r, _t: _FakeResponse(
            b"short", headers={"Content-Length": "999999"}, url="https://93.184.216.34/a.whl"
        ),
    )
    res_hdr = mgr_hdr_cap.start_install(wheel_url="https://93.184.216.34/a.whl", sync=True)
    assert res_hdr["ok"] is False and "Content-Length" in res_hdr["message"]

    # 4) PyPI _resolve_wheel_url + SHA-256 mismatch + SHA-256 pass + progress % & MB + already-installed
    monkeypatch.setattr(runtime_mod, "MAX_WHEEL_DOWNLOAD_BYTES", 1024 * 1024)
    monkeypatch.setattr(
        runtime_mod, "PYPI_JSON_ENDPOINTS", ("https://93.184.216.34/pypi/nvidia-cublas/json",)
    )
    pypi_payload = json.dumps(
        {
            "urls": [
                "not-a-dict",
                {
                    "filename": "nvidia_cublas-12.9-manylinux_x86_64.whl",
                    "url": "https://93.184.216.34/linux.whl",
                },
                {
                    "filename": "nvidia_cublas-12.9-win_amd64.whl",
                    "url": "https://93.184.216.34/win.whl",
                    "digests": {"sha256": "0" * 64},
                    "size": 0,
                },
            ]
        }
    ).encode("utf-8")

    def _pypi_bad_sha(req: urllib.request.Request, _t: float) -> _FakeResponse:
        if req.full_url.endswith("/json"):
            return _FakeResponse(pypi_payload, url=req.full_url)
        return _FakeResponse(
            valid_whl_bytes,
            headers={"Content-Length": str(len(valid_whl_bytes))},
            url=req.full_url,
        )

    mgr_sha = CudaRuntimeManager(data_dir=tmp_path / "sha_bad", url_opener=_pypi_bad_sha)
    res_bad_sha = mgr_sha.start_install(sync=True)
    assert res_bad_sha["ok"] is False and "SHA-256" in res_bad_sha["message"]

    # Empty PyPI metadata -> raises descriptive error
    mgr_no_whl = CudaRuntimeManager(
        data_dir=tmp_path / "no_whl",
        url_opener=lambda req, _t: _FakeResponse(b'{"urls": []}', url=req.full_url),
    )
    with pytest.raises(RuntimeError, match="win_amd64"):
        mgr_no_whl._resolve_wheel_url()

    # Valid SHA-256 download succeeds with downloading/extracting/ready progress events
    pypi_good = json.dumps(
        {
            "urls": [
                {
                    "filename": "nvidia_cublas-12.9-win_amd64.whl",
                    "url": "https://93.184.216.34/win.whl",
                    "digests": {"sha256": valid_sha256},
                    "size": 0,
                }
            ]
        }
    ).encode("utf-8")
    good_events: list[dict[str, Any]] = []

    class _GoodBroadcaster:
        def publish(self, ev: dict[str, Any]) -> None:
            good_events.append(ev)

    def _pypi_good_sha(req: urllib.request.Request, _t: float) -> _FakeResponse:
        if req.full_url.endswith("/json"):
            return _FakeResponse(pypi_good, url=req.full_url)
        return _FakeResponse(
            valid_whl_bytes,
            headers={"Content-Length": str(len(valid_whl_bytes))},
            url=req.full_url,
        )

    mgr_ok = CudaRuntimeManager(
        data_dir=tmp_path / "sha_ok", broadcaster=_GoodBroadcaster(), url_opener=_pypi_good_sha
    )
    res_ok = mgr_ok.start_install(sync=True)
    assert res_ok["ok"] is True and res_ok["cuda_runtime_installed"] is True
    dl_events = [e for e in good_events if e["stage"] == "downloading"]
    assert any(e["percent"] == 10 for e in dl_events)
    assert any(e["percent"] == 78 and "0.0 / 0.0 MB" in e["message"] for e in dl_events)
    ext_events = [e for e in good_events if e["stage"] == "extracting"]
    assert any(e["percent"] == 92 for e in ext_events)

    # _publish_progress clamps percent > 100 to 100 & rounds MB to 1 decimal
    mgr_ok._publish_progress(stage="ready", percent=150, message="done", cuda_runtime_mb=1.234)
    assert good_events[-1]["percent"] == 100 and good_events[-1]["cuda_runtime_mb"] == 1.2

    # Already installed fast-path
    res_again = mgr_ok.start_install(sync=True)
    assert res_again["ok"] is True and res_again["status"] == "ready"

    # Concurrent installing guard on start_install & remove_cuda
    mgr_ok._installing = True
    mgr_ok._message = ""
    res_busy = mgr_ok.start_install(wheel_url="https://93.184.216.34/win.whl")
    assert (
        res_busy["ok"] is True
        and res_busy["status"] == "installing"
        and "正在安装" in res_busy["message"]
    )
    res_rm_busy = mgr_ok.remove_cuda()
    assert res_rm_busy["ok"] is False
    mgr_ok._installing = False

    # Deferred removal when DLL is locked (OSError) + force_refresh=True on detect_gpu_info
    force_flags: list[bool] = []
    orig_detect = runtime_mod.detect_gpu_info
    monkeypatch.setattr(
        runtime_mod,
        "detect_gpu_info",
        lambda force_refresh=False: (force_flags.append(force_refresh), orig_detect())[1],
    )
    orig_unlink = Path.unlink

    def _deny_dll_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.suffix.lower() == ".dll":
            raise OSError("file locked")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _deny_dll_unlink)
    res_def = mgr_ok.remove_cuda()
    assert (
        res_def["ok"] is True
        and res_def["deferred_until_restart"] is True
        and res_def["removed"] is False
    )
    assert (mgr_ok.runtime_dir / CUDA_PENDING_REMOVE_MARKER).is_file()
    assert True in force_flags

    # Async start_install (default sync=False) returns status=installing & finishes
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    local_whl = tmp_path / "local_ok.whl"
    local_whl.write_bytes(valid_whl_bytes)
    mgr_async = CudaRuntimeManager(data_dir=tmp_path / "async_ok")
    res_async = mgr_async.start_install(local_wheel_path=str(local_whl))
    assert res_async["ok"] is True and res_async["status"] == "installing"
    assert mgr_async._thread is not None
    mgr_async._thread.join(timeout=5.0)
    assert (mgr_async.runtime_dir / "cublas64_12.dll").is_file()

    # Exact MAX_EXTRACTED_DLL_BYTES boundary allowed
    monkeypatch.setattr(runtime_mod, "MAX_EXTRACTED_DLL_BYTES", 128)
    mgr_exact = CudaRuntimeManager(data_dir=tmp_path / "exact_cap")
    assert len(mgr_exact._extract_dlls_from_wheel(local_whl)) == 2


def test_audio_capture_unaligned_fir_silero_wasapi_and_ffmpeg_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Unaligned PCM bytes never crash; default sample_width=2 works
    assert pcm_to_mono_16k_float32(b"\x00", 16000, 1, sample_width=2).size == 0
    assert pcm_to_mono_16k_float32(b"\x00\x40\xff", 16000, 1, sample_width=2).size == 1
    assert pcm_to_mono_16k_float32(b"\x00\x00\x80\x3f\xaa\xbb", 16000, 1, is_float=True).size == 1
    rs_def = _StatefulResampler(16000, 1)
    assert rs_def.push(b"\x00\x40\x7f").size == 1

    # 2) Anti-aliasing Hann FIR attenuates 12 kHz & 20 kHz above 8 kHz Nyquist (kills M200, M225, M260, M224)
    t48 = np.arange(4800, dtype=np.float32) / 48000.0
    hi_freq = np.sin(2.0 * math.pi * 12000.0 * t48).astype(np.float32)
    down_static = resample_mono_float32(hi_freq, 48000, 16000)
    rms_static = float(np.sqrt(np.mean(down_static * down_static)))
    assert 0.30 < rms_static < 0.42, (
        f"Expected 3-tap Hann FIR gain (~0.354) on 12kHz, got rms={rms_static}"
    )

    hi20 = np.sin(2.0 * math.pi * 20000.0 * t48).astype(np.float32)
    down20 = resample_mono_float32(hi20, 48000, 16000)
    rms20 = float(np.sqrt(np.mean(down20 * down20)))
    assert rms20 < 0.12, f"Expected strong Hann FIR attenuation on 20kHz, got rms={rms20}"

    rs48 = _StatefulResampler(48000, 1)
    hi_bytes = (hi_freq * 32767.0).astype(np.int16).tobytes()
    down_stream = rs48.push(hi_bytes, sample_width=2, is_float=False)
    rms_stream = float(np.sqrt(np.mean(down_stream * down_stream)))
    assert 0.30 < rms_stream < 0.42, (
        f"Expected streaming FIR gain (~0.354) on 12kHz, got rms={rms_stream}"
    )

    rs24 = _StatefulResampler(24000, 1, dst_rate=16000)
    assert rs24._kernel is not None and rs24._taps >= 3

    # 3) Mocked SileroStreamingVAD + AdaptiveVADChunker hysteresis, aggressiveness & soft pause
    probs_to_return = [0.8, 0.30, 0.30, 0.29]

    class _FakeSession:
        def run(
            self, _out: Any, feeds: dict[str, Any]
        ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            p = probs_to_return.pop(0) if probs_to_return else 0.1
            return np.array([[p]], dtype=np.float32), feeds["h"], feeds["c"]

    vad_s = SileroStreamingVAD.__new__(SileroStreamingVAD)
    vad_s._session = _FakeSession()
    vad_s._num_samples = 512
    vad_s._context_size = 64
    vad_s.reset()
    assert vad_s.score_frame(np.empty(0, dtype=np.float32)) == 0.0
    assert vad_s.score_frame(np.zeros(100, dtype=np.float32)) == 0.0
    assert vad_s.score_frame(np.zeros(412, dtype=np.float32)) == pytest.approx(0.8, abs=1e-5)

    meters: list[AudioMeterFrame] = []
    chunker = AdaptiveVADChunker(
        vad_aggressiveness="fast",
        overlap_s=0.0,
        preroll_s=0.1,
        on_meter=meters.append,
        meter_interval_s=0.05,
    )
    assert chunker.overlap_samples == 0
    assert chunker.silence_samples_limit == int(0.32 * 16000)
    assert chunker._finalize_segment(keep_overlap=False) is None

    # Inject fake Silero directly to verify exit hysteresis (prob == 0.30 + rms >= 0.003 vs rms < 0.003)
    chunker._silero = vad_s
    assert chunker.using_silero is True
    chunker._in_speech = True
    chunker._speech_chunks = [np.full(1024, 0.1, dtype=np.float32)]
    chunker._speech_len = 1024
    assert chunker._collect_speech_array().size == 1024
    # Next prob is 0.30 (exact exit threshold) with rms=0.05 -> stays voiced
    chunker._process_frame(np.full(512, 0.05, dtype=np.float32))
    assert chunker._silence_samples == 0
    # Next prob is 0.30 with rms=0.001 (< 0.003) -> unvoiced (1st silent frame)!
    chunker._process_frame(np.full(512, 0.001, dtype=np.float32))
    assert chunker._silence_samples == 512
    # 2nd silent frame (prob=0.29 < 0.30 with high rms) -> still unvoiced & meter speaking=False (kills M248 & M255!)
    chunker._process_frame(np.full(512, 0.05, dtype=np.float32))
    chunker._process_frame(np.full(512, 0.001, dtype=np.float32))
    assert chunker._silence_samples == 1536
    assert meters[-1].speaking is False
    assert (
        AudioMeterFrame(rms=0.1, peak=0.2, speaking=False, silent_seconds=1.2345).to_event()[
            "silent_seconds"
        ]
        == 1.23
    )

    # Soft-pause split once speech >= 1.2s and silence >= 0.2s
    soft_vad = AdaptiveVADChunker(
        max_chunk_s=2.4, silence_s=0.6, soft_pause_s=0.2, emit_interim=False
    )
    t14 = np.arange(int(16000 * 1.4), dtype=np.float32) / 16000.0
    speech_14 = (0.2 * np.sin(2.0 * math.pi * 300.0 * t14)).astype(np.float32)
    pause_03 = np.zeros(int(16000 * 0.3), dtype=np.float32)
    soft_segs = soft_vad.feed(np.concatenate([speech_14, pause_03]))
    assert len(soft_segs) == 1 and soft_segs[0].is_final is True

    # 4) Mocked PyAudio WASAPI enumeration & WasapiLoopbackCapture
    monkeypatch.setattr(audio_mod, "_DEVICE_CACHE", None)
    monkeypatch.setattr(audio_mod, "_import_pyaudiowpatch", lambda: None)
    devs_none, def_none, ok_none, warn_none = list_audio_devices(force_refresh=True)
    assert devs_none == [] and def_none is None and ok_none is False and warn_none
    with pytest.raises(RuntimeError, match="pyaudiowpatch"):
        WasapiLoopbackCapture(on_pcm=lambda _a: None).start()

    terminated: list[bool] = []
    stream_closed: list[bool] = []
    opened_fpb: list[int] = []
    cb_holder: list[Any] = []

    class _FakeStream:
        def start_stream(self) -> None:
            pass

        def stop_stream(self) -> None:
            stream_closed.append(True)

        def close(self) -> None:
            stream_closed.append(True)

    class _FakePA:
        def __init__(self, fail_wasapi: bool = False) -> None:
            self._fail = fail_wasapi

        def get_host_api_info_by_type(self, _t: int) -> dict[str, Any]:
            if self._fail:
                raise OSError("no wasapi")
            return {"index": 2}

        def get_default_wasapi_loopback(self) -> dict[str, Any]:
            raise RuntimeError("no default")

        def get_loopback_device_info_generator(self) -> Any:
            yield {
                "index": 5,
                "name": "Speakers",
                "defaultSampleRate": 48000,
                "maxInputChannels": 2,
            }
            yield {
                "index": 6,
                "name": "HDMI [Loopback]",
                "defaultSampleRate": 48000,
                "maxInputChannels": 2,
            }

        def get_device_count(self) -> int:
            return 8

        def get_device_info_by_index(self, idx: int) -> dict[str, Any]:
            if idx == 5:
                return {
                    "index": 5,
                    "hostApi": 2,
                    "name": "Speakers",
                    "defaultSampleRate": 48000,
                    "maxInputChannels": 2,
                }
            if idx == 7:
                return {
                    "index": 7,
                    "hostApi": 2,
                    "name": "Mic 4ch",
                    "defaultSampleRate": 48000,
                    "maxInputChannels": 4,
                }
            return {
                "index": idx,
                "hostApi": 0,
                "name": "Other",
                "defaultSampleRate": 48000,
                "maxInputChannels": 0,
            }

        def open(self, **kw: Any) -> _FakeStream:
            opened_fpb.append(int(kw["frames_per_buffer"]))
            cb_holder.append(kw["stream_callback"])
            return _FakeStream()

        def terminate(self) -> None:
            terminated.append(True)

    fake_mod = types.SimpleNamespace(
        paWASAPI=13, paFloat32=1, paInt16=8, paContinue=0, PyAudio=lambda: _FakePA(fail_wasapi=True)
    )
    monkeypatch.setattr(audio_mod, "_import_pyaudiowpatch", lambda: fake_mod)
    d_err, _, ok_err, warn_err = list_audio_devices(force_refresh=True)
    assert d_err == [] and ok_err is False and "WASAPI" in warn_err and terminated

    terminated.clear()
    fake_mod.PyAudio = lambda: _FakePA(fail_wasapi=False)
    devs, def_id, wasapi_ok, _ = list_audio_devices(force_refresh=True)
    assert wasapi_ok is True and def_id == "wasapi-loopback-5" and terminated
    assert devs[0].name == "Speakers [Loopback]" and devs[0].is_default is True
    assert devs[1].name == "HDMI [Loopback]"
    mic_dev = next(d for d in devs if d.id == "wasapi-input-7")
    assert mic_dev.channels == 2

    received_pcm: list[np.ndarray] = []
    got_pcm = threading.Event()

    def _on_cap_pcm(arr: np.ndarray) -> None:
        if float(np.max(np.abs(arr))) > 0.01:
            received_pcm.append(arr)
            got_pcm.set()

    cap = WasapiLoopbackCapture(device_id="wasapi-loopback-5", on_pcm=_on_cap_pcm)
    cap.start()
    assert opened_fpb and opened_fpb[0] == int(48000 * 0.08)
    cb_holder[0](np.full(960, 0.25, dtype=np.float32).tobytes(), 480, {}, 0)
    assert got_pcm.wait(timeout=2.0) and received_pcm[0].size > 0
    cap.stop()
    assert len(stream_closed) >= 2

    # 5) MediaFileAudioSource errors, unaligned ffmpeg stdout byte-carry & >16KB stderr anti-deadlock
    with pytest.raises(FileNotFoundError):
        MediaFileAudioSource(tmp_path / "missing.wav", on_pcm=lambda _a: None).start()

    fake_mp4 = tmp_path / "demo.mp4"
    fake_mp4.write_bytes(b"mp4")
    monkeypatch.setattr(audio_mod, "resolve_binary", lambda _n: None)
    with pytest.raises(RuntimeError, match="ffmpeg"):
        MediaFileAudioSource(fake_mp4, on_pcm=lambda _a: None, ffmpeg_bin="no_such_ffmpeg").start()

    # Non-PCM / unsupported sample width WAV rejected by _can_use_native_wav
    bad_wav = tmp_path / "w3.wav"
    with wave.open(str(bad_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(3)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00\x00")
    assert MediaFileAudioSource(bad_wav, on_pcm=lambda _a: None)._can_use_native_wav() is False

    # Short unaligned pipe reads (5 bytes + 3 bytes -> 2 exact float32 samples [0.25, -0.5])
    expected_floats = np.array([0.25, -0.5], dtype=np.float32)
    raw_f32 = expected_floats.tobytes()

    class _ShortChunkPipe:
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = list(parts)

        def read(self, _n: int = -1) -> bytes:
            return self._parts.pop(0) if self._parts else b""

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self, out_parts: list[bytes], err_parts: list[bytes], rc: int) -> None:
            self.stdout = _ShortChunkPipe(out_parts)
            self.stderr = _ShortChunkPipe(err_parts)
            self._rc = rc

        def poll(self) -> int:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            return self._rc

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    collected: list[np.ndarray] = []
    eof_called: list[bool] = []
    src_align = MediaFileAudioSource(
        fake_mp4, on_pcm=collected.append, on_eof=lambda: eof_called.append(True), playback_rate=0.0
    )
    src_align._proc = _FakeProc([raw_f32[:2], raw_f32[2:5], raw_f32[5:]], [], 0)  # type: ignore[assignment]
    src_align._pump_loop()
    assert eof_called == [True]
    np.testing.assert_allclose(np.concatenate(collected), expected_floats)

    # Large stderr (>20 KB) + non-zero exit code -> drained cleanly, on_error called with tail!
    errors_seen: list[str] = []
    src_err = MediaFileAudioSource(
        fake_mp4, on_pcm=lambda _a: None, on_error=errors_seen.append, playback_rate=0.0
    )
    src_err._proc = _FakeProc(
        [], [b"W" * 5000, b"X" * 5000, b"Y" * 5000, b"Z" * 5000, b"FATAL_TAIL"], 1
    )  # type: ignore[assignment]
    src_err._pump_loop()
    assert errors_seen and "FATAL_TAIL" in errors_seen[0]

    # Pacing sleep + WAV read error callback + stop() thread join
    ok_wav = tmp_path / "pace.wav"
    with wave.open(str(ok_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes((np.zeros(3200, dtype=np.int16)).tobytes())
    t0 = time.monotonic()
    paced_eof = threading.Event()
    src_pace = MediaFileAudioSource(
        ok_wav, on_pcm=lambda _a: None, on_eof=paced_eof.set, playback_rate=4.0
    )
    src_pace.start()
    assert paced_eof.wait(timeout=3.0)
    assert (time.monotonic() - t0) >= 0.03
    src_pace.stop()
    assert src_pace._thread is None

    wav_errors: list[str] = []
    src_wav_err = MediaFileAudioSource(
        tmp_path / "corrupt.wav",
        on_pcm=lambda _a: None,
        on_error=wav_errors.append,
        playback_rate=0.0,
    )
    src_wav_err._pump_wav_loop()
    assert wav_errors and "WAV" in wav_errors[0]
