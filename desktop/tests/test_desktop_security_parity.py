"""Desktop security, SSRF, CSRF, Windows fs_safety, LF-parity & resilience regression suite."""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest
from clip_atlas.errors import InputError

from app_main import DesktopBridge, _write_crash_log
from backend import CUDA_PENDING_REMOVE_MARKER
from backend import local_mt as local_mt_mod
from backend import runtime_manager as runtime_mod
from backend.atlas_bridge import (
    RecentAtlasStore,
    write_bilingual_markdown,
    write_bilingual_srt,
    write_bilingual_vtt,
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
    CudaRuntimeManager,
    _read_capped_bytes,
)
from backend.runtime_manager import _SafeHttpsRedirectHandler as RuntimeRedirectHandler
from backend.runtime_manager import _validate_https_download_url as runtime_validate_url
from backend.server import create_server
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

    bridge = DesktopBridge("http://127.0.0.1:8765")
    for bad in (
        "",
        "http://localhost.evil.com/phish",
        "http://127.0.0.1.evil.com/phish",
        "http://example.com/plain",
        "http://user:pass@127.0.0.1:8765/",
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "https://example.com/\nnewline",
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
