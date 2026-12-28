from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from clip_atlas import cli, fs_safety, pipeline
from clip_atlas.errors import AuditError, InputError
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    MediaBundle,
    ParsedMedia,
    SourceKind,
)
from clip_atlas.sources import RssSourceOptions, WebSourceOptions, rss, url_guard, ytdlp

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _sample_doc(*, title: str = "Security Demo") -> AtlasDocument:
    return AtlasDocument(
        doc_id="0123456789abcdef",
        title=title,
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Meaningful Topic", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=0, end_ms=4000, text_primary="Clean line", chapter_id=0)],
    )


def test_auditor_script_parser_and_uri_security_fixes() -> None:
    good = render_html(_sample_doc())

    # 1. Script-tag parser closes both regex bypasses (trailing space & spoofed type attr)
    script_bypasses = [
        "<script>alert(1)</script >",
        "<script>alert(1)</script\n>",
        "<script data-x='type=\"application/json\"'>alert(1)</script>",
        "<script title=x data-y=\"type='application/json'\">alert(1)</script>",
        '<script id="evil-json" type="application/json">{}</script>',
        '<script id="atlas-user-notes" type="application/json" src="local.js"></script>',
        '<script src="local.js" />',
    ]
    for frag in script_bypasses:
        with pytest.raises(AuditError):
            audit_html(good.replace("</body>", frag + "</body>"))

    # 2. Active data: XML/ECMAScript URIs & SVG/<input> external resource loads are blocked
    uri_and_ext_bypasses = [
        '<a href="data:application/xhtml+xml;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==">x</a>',
        '<a href="data:text/xml;base64,PHg+PC94Pg==">x</a>',
        '<a href="data:application/ecmascript,alert(1)">x</a>',
        '<a href="data:,alert(1)">x</a>',
        '<svg><use href="https://evil.example/x.svg#a"></use></svg>',
        '<svg><image href="https://evil.example/x.png"></image></svg>',
        '<svg><image xlink:href="https://evil.example/x.png"></image></svg>',
        '<svg><script href="https://evil.example/x.js"></script></svg>',
        '<input type="image" src="https://evil.example/track.png">',
    ]
    for frag in uri_and_ext_bypasses:
        with pytest.raises(AuditError):
            audit_html(good.replace("</body>", frag + "</body>"))

    # Safe raster data URIs & srcset remain valid
    safe = (
        '<img src="data:image/webp;base64,AAAA"><img srcset="data:image/webp;base64,//4vLw== 1x, ">'
    )
    assert audit_html(good.replace("</body>", safe + "</body>")).doc_id == "0123456789abcdef"


def test_builder_autoescape_and_nested_parent_dirs(tmp_path: Path) -> None:
    xss_title = '<b>Title & </title><img src=x onerror="alert(1)"></b>'
    doc = _sample_doc(title=xss_title)
    nested_out = tmp_path / "deep" / "nested" / "atlas.html"

    html = render_html(doc, output_path=nested_out)
    assert nested_out.is_file()
    assert '<h1 id="doc-title">&lt;b&gt;Title &amp;' in html
    assert "<img src=x" not in html
    assert audit_html(html).title == xss_title


def test_url_guard_backslash_userinfo_and_c1_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    public = [(0, 0, 0, "", ("93.184.216.34", 0))]
    monkeypatch.setattr("clip_atlas.sources.url_guard.socket.getaddrinfo", lambda *_a, **_k: public)

    blocked = [
        "http://127.0.0.1\\@example.com/",
        "https://example.com\\path",
        "http://user:pass@example.com/",
        "http://@example.com/",
        "https://example.com/\x7fbad",
        "https://example.com/\x85bad",
        "https://example.com/\x9fbad",
    ]
    for bad_url in blocked:
        with pytest.raises(InputError):
            url_guard.validate_http_url(bad_url)

    assert url_guard.validate_http_url("https://example.com/ok?a=1") == "https://example.com/ok?a=1"


def test_fs_safety_boundaries_and_direct_oom_guard(tmp_path: Path) -> None:
    assert fs_safety.is_safe_filename_token("clip 01") is True
    for bad in ("a\x1fb", "a\x7fb", "a\x80b", "a\x9fb"):
        assert fs_safety.is_safe_filename_token(bad) is False, bad
    assert fs_safety.is_windows_reserved_name("COM10") is False
    assert fs_safety.is_windows_reserved_name("LPT10") is False

    with pytest.raises(InputError, match="Unsupported URI scheme"):
        fs_safety.reject_unsupported_uri_scheme("  file:///etc/passwd")

    # Direct pre-read OOM check rejects oversized non-UTF-8 file BEFORE reading/decoding
    oversized = tmp_path / "huge.html"
    oversized.write_bytes(b"\xff\xfe" * 64)
    with pytest.raises(AuditError, match=r"exceeds 2\.5 MB limit"):
        fs_safety.read_audit_html_text(oversized, max_bytes=32)


def test_rss_read_capped_chunk_sizes_and_ytdlp_auto_sub_flag(tmp_path: Path) -> None:
    class _ChunkedReader:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)
            self.requested_sizes: list[int] = []

        def read(self, size: int = -1, /) -> bytes:
            self.requested_sizes.append(size)
            return self._chunks.pop(0) if self._chunks else b""

    reader = _ChunkedReader([b"a" * 50, b"b" * 50, b"c"])
    with pytest.raises(InputError, match="byte cap"):
        rss._read_capped(reader, limit=100, url="https://feeds.example.com/f.xml")
    assert reader.requested_sizes == [101, 51, 1]

    opts = WebSourceOptions(url="https://v.example.com/a", work_dir=tmp_path)
    assert ytdlp._maybe_fetch_auto_subtitles("/bin/yt-dlp", opts, opts.url, {}) is False


def test_schema_pipeline_and_cli_probe_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = MediaBundle(source_kind=SourceKind.LOCAL_AUDIO, title="Mono")
    assert ParsedMedia(bundle=bundle).is_bilingual is False

    default_opts = BuildOptions()
    assert default_opts.episode_index == 0
    frozen_attr = "title"
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(default_opts, frozen_attr, "mutated")

    vtt = FIXTURES / "dirty_youtube.vtt"
    seen_rss: list[RssSourceOptions] = []

    def fake_rss(opts: RssSourceOptions) -> MediaBundle:
        seen_rss.append(opts)
        return MediaBundle(
            source_kind=SourceKind.PODCAST_RSS,
            title="Pod",
            source_url=opts.feed_url,
            subtitle_paths=[str(vtt)],
        )

    monkeypatch.setattr(pipeline, "load_rss_source", fake_rss)
    nested_work = tmp_path / "lvl1" / "lvl2" / "work"
    out_html = tmp_path / "out.html"
    run_build_pipeline(
        BuildOptions(rss_url="https://f.ex/feed.xml", output_path=out_html, work_dir=nested_work)
    )
    assert seen_rss[0].episode_index == 0
    assert (nested_work / "atlas.json").is_file()

    # _probe_tool enforces check=False and preserves stdout -> stderr -> exe fallback order
    def run_stdout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        assert kwargs["capture_output"] is True
        return subprocess.CompletedProcess(
            cmd, 0, stdout="ffmpeg version 7.1\nmore\n", stderr="err"
        )

    def run_stderr(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="v20.11.0\nline2")

    def run_empty(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("clip_atlas.cli.shutil.which", return_value="/usr/bin/tool"):
        with patch("clip_atlas.cli.subprocess.run", side_effect=run_stdout):
            assert cli._probe_tool("tool") == "ffmpeg version 7.1"
        with patch("clip_atlas.cli.subprocess.run", side_effect=run_stderr):
            assert cli._probe_tool("tool") == "v20.11.0"
        with patch("clip_atlas.cli.subprocess.run", side_effect=run_empty):
            assert cli._probe_tool("tool") == "/usr/bin/tool"
