from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from clip_atlas import fs_safety, sources
from clip_atlas.cli import _probe_tool, app
from clip_atlas.errors import AuditError, ExternalToolError, InputError
from clip_atlas.render import MAX_HTML_BYTES, audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind
from clip_atlas.sources import WebSourceOptions

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _sample_doc(*, source_url: str | None = None) -> AtlasDocument:
    return AtlasDocument(
        doc_id="0123456789abcdef",
        title="Security Audit Demo",
        source_kind=SourceKind.WEB_VIDEO if source_url else SourceKind.LOCAL_AUDIO,
        source_url=source_url,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Intro Topic", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=0, end_ms=4000, text_primary="Clean line", chapter_id=0)],
    )


def test_fs_safety_helpers_and_ytdlp_reserved_video_ids(tmp_path: Path) -> None:
    for bad in ("NUL", "nul.html", "CON", "con .txt", "COM1", "LPT9.srt", "CONIN$"):
        assert fs_safety.is_windows_reserved_name(bad) is True, bad
    assert fs_safety.is_windows_reserved_name("index.html") is False

    for bad_tok in ("", "  ", ".", "..", "abc.", "a/b", "a\\b", "foo:bar", "a*b", "x\x00y", "NUL"):
        assert fs_safety.is_safe_filename_token(bad_tok) is False, bad_tok
    assert fs_safety.is_safe_filename_token("dQw4w9WgXcQ") is True

    existing_dir = tmp_path / "dir_target"
    existing_dir.mkdir()
    existing_file = tmp_path / "file_target"
    existing_file.write_text("hi", encoding="utf-8")

    assert fs_safety.validate_safe_output_path(tmp_path / "ok.html") == tmp_path / "ok.html"
    assert fs_safety.validate_safe_work_dir(existing_dir) == existing_dir
    assert fs_safety.validate_safe_work_dir(tmp_path / "new_work") == tmp_path / "new_work"

    for bad_out in (tmp_path / "NUL.html", tmp_path / "COM1" / "a.html", existing_dir):
        with pytest.raises(InputError):
            fs_safety.validate_safe_output_path(bad_out)
    with pytest.raises(InputError, match="parent is not a directory"):
        fs_safety.validate_safe_output_path(existing_file / "out.html")

    for bad_work in (tmp_path / "CON", existing_file, existing_file / "sub"):
        with pytest.raises(InputError):
            fs_safety.validate_safe_work_dir(bad_work)

    fs_safety.reject_unsupported_uri_scheme("clip.vtt")
    fs_safety.reject_unsupported_uri_scheme("https://example.com/v")
    for bad_uri in ("file:///C:/clip.vtt", "ftp://example.com/a", "javascript:alert(1)"):
        with pytest.raises(InputError, match="Unsupported URI scheme"):
            fs_safety.reject_unsupported_uri_scheme(bad_uri)

    # _safe_video_id blocks Windows reserved device names & colons
    public = [(0, 0, 0, "", ("93.184.216.34", 0))]
    for bad_vid in ("NUL", "CON", "COM1", "nul", "foo:bar", "abc:def"):
        payload = {"id": bad_vid, "title": "Bad", "duration": 5}
        proc = subprocess.CompletedProcess(["yt-dlp"], 0, stdout=json.dumps(payload), stderr="")
        with (
            patch("clip_atlas.sources.ytdlp.socket.getaddrinfo", return_value=public),
            patch("clip_atlas.sources.ytdlp.shutil.which", return_value="/bin/yt-dlp"),
            patch("clip_atlas.sources.ytdlp.subprocess.run", return_value=proc),
            pytest.raises(ExternalToolError, match="unsafe video id"),
        ):
            sources.load_web_source(
                WebSourceOptions("https://v.example.com/w", tmp_path / bad_vid.encode().hex())
            )


def test_cli_windows_safety_oserror_probe_rc_and_lf_byte_parity(tmp_path: Path) -> None:
    runner = CliRunner()
    vtt = str(FIXTURES / "dirty_youtube.vtt")
    existing_dir = tmp_path / "out_dir"
    existing_dir.mkdir()
    existing_file = tmp_path / "work_file"
    existing_file.write_text("x", encoding="utf-8")

    # 1. Reserved names, dir-as-output, file-as-work-dir, file:/// input -> clean exit 2
    bad_invocations = [
        ["build", vtt, "-o", str(tmp_path / "NUL.html")],
        ["build", vtt, "-o", str(tmp_path / "COM1.html")],
        ["build", vtt, "-o", str(existing_dir)],
        ["build", vtt, "-o", str(tmp_path / "ok.html"), "--work-dir", str(existing_file)],
        ["build", vtt, "-o", str(tmp_path / "ok.html"), "--work-dir", str(tmp_path / "CON")],
        ["build", "file:///C:/temp/clip.vtt", "-o", str(tmp_path / "ok.html")],
    ]
    for argv in bad_invocations:
        res = runner.invoke(app, argv)
        assert res.exit_code == 2, (argv, res.output)
        assert "[OK]" not in res.output
        assert "Traceback" not in res.output

    # 2. Uncaught OSError in build & audit converts cleanly to exit 2
    with patch("clip_atlas.cli.run_build_pipeline", side_effect=PermissionError("denied")):
        res_os = runner.invoke(app, ["build", vtt, "-o", str(tmp_path / "x.html")])
    assert res_os.exit_code == 2
    assert "Traceback" not in res_os.output

    with patch("clip_atlas.fs_safety.read_audit_html_text", side_effect=PermissionError("locked")):
        res_aud_os = runner.invoke(app, ["audit", str(tmp_path / "locked.html")])
    assert res_aud_os.exit_code == 2

    # 3. _probe_tool reports non-zero returncode as ERROR
    with (
        patch("clip_atlas.cli.shutil.which", return_value="/usr/bin/broken"),
        patch(
            "clip_atlas.cli.subprocess.run",
            return_value=subprocess.CompletedProcess(["/usr/bin/broken"], 2, "", "crash"),
        ),
    ):
        assert _probe_tool("broken") == "ERROR (exit 2)"

    # 4. LF output on disk & exact byte parity between CLI audit and audit_html
    out_html = tmp_path / "lf_clean.html"
    res_ok = runner.invoke(app, ["build", vtt, "-o", str(out_html), "--title", "LF Parity"])
    assert res_ok.exit_code == 0, res_ok.output
    raw_bytes = out_html.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert len(fs_safety.read_audit_html_text(out_html, MAX_HTML_BYTES).encode("utf-8")) == len(
        raw_bytes
    )

    crlf_html = tmp_path / "crlf.html"
    crlf_bytes = raw_bytes.replace(b"\n", b"\r\n")
    crlf_html.write_bytes(crlf_bytes)
    decoded_crlf = fs_safety.read_audit_html_text(crlf_html, MAX_HTML_BYTES)
    assert len(decoded_crlf.encode("utf-8")) == len(crlf_bytes)


def test_url_guard_ipv6_and_ipv4_ssrf_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_dns(*_a: object, **_k: object) -> list[object]:
        raise AssertionError("IP literals must not consult DNS")

    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", no_dns)
    blocked_literals = [
        "https://[64:ff9b::7f00:1]/",
        "https://[64:ff9b:1::1]/",
        "https://[::127.0.0.1]/",
        "https://[::ffff:0:127.0.0.1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[::ffff:169.254.169.254]/",
        "https://[::ffff:224.0.0.1]/",
        "https://[fec0::1]/",
        "https://[ff02::1]/",
        "https://[ff0e::1]/",
        "https://[100::1]/",
        "https://[2001:db8::1]/",
        "https://224.0.0.1/",
        "https://0.0.0.0/",
        "https://100.64.0.1/",
    ]
    for url in blocked_literals:
        with pytest.raises(InputError, match="private"):
            sources.validate_http_url(url)

    # IPv4-mapped public address unwraps cleanly to public IPv4
    assert sources.validate_http_url("https://[::ffff:93.184.216.34]/ok").startswith("https://[")

    # DNS resolving to NAT64 / multicast rejected fail-closed
    for bad_ip in ("64:ff9b::7f00:1", "224.0.0.1", "fec0::1", "ff02::1"):
        monkeypatch.setattr(
            "clip_atlas.sources.ytdlp.socket.getaddrinfo",
            lambda *_a, ip=bad_ip, **_k: [(0, 0, 0, "", (ip, 0))],
        )
        with pytest.raises(InputError, match="private"):
            sources.validate_http_url("https://rebind.example.com/v")


def test_audit_html_expanded_attrs_path_leaks_source_url_and_no_fps(tmp_path: Path) -> None:
    good = render_html(_sample_doc())

    # 1. Zero false positives: WebP srcset with "//" & trailing comma + user-notes CSS url()
    webp_srcset = '<img srcset="data:image/webp;base64,//4vLw== 1x, ">'
    assert audit_html(good.replace("</body>", webp_srcset + "</body>")).doc_id == "0123456789abcdef"

    notes_css = good.replace(
        '<script id="atlas-user-notes" type="application/json">{}</script>',
        '<script id="atlas-user-notes" type="application/json">'
        '{"stars":[0],"notes":{"0":"url(https://cdn.example.com/a.png)"}}</script>',
    )
    assert audit_html(notes_css).doc_id == "0123456789abcdef"

    # 2. Expanded dangerous HTML attrs blocked
    bad_html_fragments = [
        '<img srcset="javascript:alert(1) 1x">',
        '<img srcset="data:image/webp;base64,//4vLw== 1x, https://evil.example/x.png 2x">',
        '<a href="#x" ping="https://evil.example/track">x</a>',
        '<blockquote cite="javascript:alert(1)">q</blockquote>',
        '<iframe srcdoc="hello"></iframe>',
        '<table background="https://evil.example/bg.png"></table>',
        '<html manifest="https://evil.example/app.manifest"></html>',
    ]
    for frag in bad_html_fragments:
        with pytest.raises(AuditError):
            audit_html(good.replace("</body>", frag + "</body>"))

    # 3. Expanded path leaks blocked (including INSIDE atlas-data JSON ONLY, not in title!)
    bad_paths = [
        "file://C:/secret.mp4",
        "file://localhost/C:/secret.mp4",
        "file://server/share/secret.mp4",
        "//server/share/secret.mp4",
    ]
    for leak in bad_paths:
        with pytest.raises(AuditError, match="Local machine absolute path leak"):
            audit_html(good.replace("Clean line", leak))
    with pytest.raises(AuditError, match="Local machine absolute path leak"):
        audit_html(good.replace("Clean line", r"C:\\Users\\alice\\only_in_json.mp4"))

    # 4. Unsafe doc.source_url inside atlas-data rejected offline
    for bad_src in ("javascript:alert(1)", "https://example.com/bad\\nurl"):
        tampered = good.replace('"source_url":null', f'"source_url":"{bad_src}"')
        with pytest.raises(AuditError, match="source_url"):
            audit_html(tampered)

    # 5. render_html rejects reserved output path & writes LF
    with pytest.raises(InputError, match="reserved device name"):
        render_html(_sample_doc(), output_path=tmp_path / "NUL.html")
    out_file = tmp_path / "clean.html"
    render_html(_sample_doc(source_url="https://example.com/watch?v=1"), output_path=out_file)
    assert b"\r\n" not in out_file.read_bytes()
