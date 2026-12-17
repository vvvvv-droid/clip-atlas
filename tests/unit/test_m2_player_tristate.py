from __future__ import annotations

import functools
import json
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import Route, sync_playwright

from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, Keyframe, SourceKind

ROOT = Path(__file__).resolve().parents[2]
PLAYER_JS = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js" / "player.js"
FIXTURES = ROOT / "tests" / "fixtures"
MINI_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        _ = (format, args)


@contextmanager
def _serve_directory(directory: Path) -> Iterator[str]:
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fulfill_embed_stub(route: Route) -> None:
    route.fulfill(
        status=200,
        content_type="text/html; charset=utf-8",
        body="<!DOCTYPE html><title>Embed Stub</title>",
    )


def _make_remote_doc(
    source_url: str, *, source_kind: SourceKind = SourceKind.WEB_VIDEO
) -> AtlasDocument:
    return AtlasDocument(
        doc_id="1234abcd5678ef90",
        title="M2 Tri-State Player Test",
        source_kind=source_kind,
        source_url=source_url,
        duration_ms=30_000,
        chapters=[
            Chapter(id=0, title="Opening Overview", start_ms=0, end_ms=12_000, cue_ids=[0]),
            Chapter(id=1, title="Deep Architecture", start_ms=12_000, end_ms=30_000, cue_ids=[1]),
        ],
        cues=[
            Cue(
                id=0,
                start_ms=1_000,
                end_ms=5_000,
                text_primary="Welcome to the architecture walkthrough.",
                chapter_id=0,
            ),
            Cue(
                id=1,
                start_ms=12_000,
                end_ms=20_000,
                text_primary="Three-state player degrades gracefully.",
                chapter_id=1,
            ),
        ],
        keyframes=[
            Keyframe(id=0, timestamp_ms=1_000, chapter_id=0, webp_base64=MINI_WEBP, phash="0" * 16),
        ],
    )


def test_player_js_build_embed_and_external_jump_urls_via_node() -> None:
    script = f"""
    require({json.dumps(PLAYER_JS.as_posix())});
    const P = globalThis.ClipAtlas.player;
    const out = {{
      ytWatch: P.buildEmbedUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1", 42500),
      ytWatchAuto: P.buildEmbedUrl("https://m.youtube.com/watch?v=dQw4w9WgXcQ", 42500, true),
      ytShortLink: P.buildEmbedUrl("https://youtu.be/dQw4w9WgXcQ?t=9", 15000),
      ytShorts: P.buildEmbedUrl("https://www.youtube.com/shorts/abcDEF_1234", 5900),
      biliStd: P.buildEmbedUrl("https://www.bilibili.com/video/BV1xx411c7mD/?p=1", 90000),
      biliBare: P.buildEmbedUrl("https://bilibili.com/video/BV1AB411c7mD", -500),
      podcastRss: P.buildEmbedUrl("https://feeds.example.com/podcast/ep1.mp3", 10000),
      evilYtHost: P.buildEmbedUrl("https://evil-youtube.com/watch?v=dQw4w9WgXcQ", 1000),
      evilBiliHost: P.buildEmbedUrl("https://evil-bilibili.com/video/BV1xx411c7mD", 1000),
      xssId: P.buildEmbedUrl("https://www.youtube.com/watch?v=abc<script>", 1000),
      jsScheme: P.buildEmbedUrl("javascript:alert(1)", 1000),
      fileScheme: P.buildEmbedUrl("file:///C:/video.mp4", 1000),
      dataScheme: P.buildEmbedUrl("data:text/html,<h1>x</h1>", 1000),
      ftpScheme: P.buildEmbedUrl("ftp://youtube.com/watch?v=dQw4w9WgXcQ", 1000),
      badEmpty: P.buildEmbedUrl("", 1000),
      badType: P.buildEmbedUrl(null, 1000),
      nanTime: P.buildEmbedUrl("https://youtu.be/dQw4w9WgXcQ", Number.NaN),
      extNormal: P.buildExternalJumpUrl("https://example.com/watch?v=1&t=3#top", 25900),
      extNan: P.buildExternalJumpUrl("https://example.com/watch?v=1", Number.NaN),
      extNeg: P.buildExternalJumpUrl("https://example.com/watch?v=1", -4000),
      extJs: P.buildExternalJumpUrl("javascript:alert(1)", 1000),
      extFile: P.buildExternalJumpUrl("file:///tmp/demo.mp4", 1000),
      extBadUrl: P.buildExternalJumpUrl("https://[::1", 1000),
    }};
    console.log(JSON.stringify(out));
    """
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert (
        res["ytWatch"] == "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=42&autoplay=0"
    )
    assert res["ytWatchAuto"] == (
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=42&autoplay=1"
    )
    assert res["ytShortLink"] == (
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=15&autoplay=0"
    )
    assert (
        res["ytShorts"] == "https://www.youtube-nocookie.com/embed/abcDEF_1234?start=5&autoplay=0"
    )
    assert res["biliStd"] == "https://player.bilibili.com/player.html?bvid=BV1xx411c7mD&t=90"
    assert res["biliBare"] == "https://player.bilibili.com/player.html?bvid=BV1AB411c7mD&t=0"
    assert res["nanTime"] == "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=0&autoplay=0"
    for bad_key in (
        "podcastRss",
        "evilYtHost",
        "evilBiliHost",
        "xssId",
        "jsScheme",
        "fileScheme",
        "dataScheme",
        "ftpScheme",
        "badEmpty",
        "badType",
        "extJs",
        "extFile",
        "extBadUrl",
    ):
        assert res[bad_key] is None, f"Expected None for {bad_key}, got {res[bad_key]!r}"
    assert res["extNormal"] == "https://example.com/watch?v=1&t=25#top"
    assert res["extNan"] == "https://example.com/watch?v=1&t=0"
    assert res["extNeg"] == "https://example.com/watch?v=1&t=0"


def test_e2e_file_protocol_degrades_without_iframe_and_upgrades_to_local_video(
    tmp_path: Path,
) -> None:
    yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    out_html = tmp_path / "yt_file_mode.html"
    static_html = render_html(_make_remote_doc(yt_url), output_path=out_html)
    assert "<iframe" not in static_html.lower()
    assert audit_html(static_html).source_url == yt_url

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.add_init_script(
            "window.__opened = [];"
            "window.open = (url, target, feat) => { window.__opened.push([url, target, feat]); };"
        )
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # State 3 under file://: ZERO iframes, cover shown, status explains file:// external jump
        assert page.locator("iframe").count() == 0
        assert page.locator("img.cover-img").count() == 1
        assert "file://" in page.locator("#player-status").inner_text()

        # Clicking cue opens external timestamp URL in new tab with noopener,noreferrer
        page.locator(".cue-row").nth(1).click()
        opened = page.evaluate("window.__opened")
        assert len(opened) == 1
        assert opened[0] == [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12",
            "_blank",
            "noopener,noreferrer",
        ]

        # Mounting local MP4 upgrades seamlessly to State 1 (<video.media-el>)
        page.set_input_files("#file-input", str(FIXTURES / "sample_15s.mp4"))
        page.wait_for_selector("video.media-el")
        assert page.locator("iframe").count() == 0
        assert not page.locator("#player-controls").is_hidden()
        assert errors == []
        browser.close()


def test_e2e_http_hosted_embed_seek_export_audit_and_local_upgrade(tmp_path: Path) -> None:
    yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    out_html = tmp_path / "yt_http_mode.html"
    exported_path = tmp_path / "yt_exported.html"
    render_html(_make_remote_doc(yt_url), output_path=out_html)

    with _serve_directory(tmp_path) as base_url, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.route("https://www.youtube-nocookie.com/**", _fulfill_embed_stub)

        page.goto(f"{base_url}/{out_html.name}", wait_until="domcontentloaded")

        # State 2 under http://: safe sandboxed iframe rendered with nocookie embed URL
        frame = page.locator("iframe.media-el.embed-frame")
        assert frame.count() == 1
        assert frame.get_attribute("src") == (
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=0&autoplay=0"
        )
        assert frame.get_attribute("referrerpolicy") == "no-referrer"
        assert frame.get_attribute("sandbox") == (
            "allow-scripts allow-same-origin allow-presentation"
        )
        assert frame.get_attribute("allowfullscreen") is not None

        # Clicking cue seeks iframe timestamp with autoplay=1
        page.locator(".cue-row").nth(1).click()
        assert frame.get_attribute("src") == (
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?start=12&autoplay=1"
        )

        # Exporting annotated HTML strips runtime iframe cleanly and passes audit_html
        page.locator(".star-btn").first.click()
        with page.expect_download() as dl_info:
            page.locator("#export-html-btn").click()
        dl_info.value.save_as(str(exported_path))
        exported_html = exported_path.read_text(encoding="utf-8")
        assert "<iframe" not in exported_html.lower()
        assert "youtube-nocookie.com/embed/dQw4w9WgXcQ" not in exported_html
        assert audit_html(exported_html).doc_id == "1234abcd5678ef90"

        # Mounting local MP4 replaces runtime iframe with native <video.media-el> (State 1)
        page.set_input_files("#file-input", str(FIXTURES / "sample_15s.mp4"))
        page.wait_for_selector("video.media-el")
        assert page.locator("iframe").count() == 0
        assert errors == []
        browser.close()


def test_e2e_http_hosted_unsupported_podcast_stays_in_state3(tmp_path: Path) -> None:
    rss_audio_url = "https://feeds.example.com/podcast/episode-42.mp3"
    out_html = tmp_path / "podcast_http_mode.html"
    render_html(
        _make_remote_doc(rss_audio_url, source_kind=SourceKind.PODCAST_RSS),
        output_path=out_html,
    )

    with _serve_directory(tmp_path) as base_url, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.add_init_script(
            "window.__opened = [];"
            "window.open = (url, target, feat) => { window.__opened.push([url, target, feat]); };"
        )
        page.goto(f"{base_url}/{out_html.name}", wait_until="domcontentloaded")

        # Unsupported host / podcast RSS audio: NEVER create a broken iframe
        assert page.locator("iframe").count() == 0
        assert "不支持页内嵌入" in page.locator("#player-status").inner_text()
        page.locator(".cue-row").nth(1).click()
        assert page.evaluate("window.__opened") == [
            [f"{rss_audio_url}?t=12", "_blank", "noopener,noreferrer"]
        ]
        assert errors == []
        browser.close()
