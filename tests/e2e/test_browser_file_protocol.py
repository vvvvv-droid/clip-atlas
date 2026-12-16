from __future__ import annotations

import shutil
from pathlib import Path

from playwright.sync_api import sync_playwright

from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HERMES_FFMPEG_DIR = (
    Path.home() / "AppData" / "Local" / "hermes" / "tools" / "ffmpeg-9.0.1-win32-x64" / "bin"
)


def _find_tool(name: str) -> str:
    on_path = shutil.which(name)
    if on_path:
        return on_path
    exe = HERMES_FFMPEG_DIR / f"{name}.exe"
    return str(exe) if exe.is_file() else name


def test_file_protocol_zero_errors_xss_search_and_storage_fallback(tmp_path: Path) -> None:
    out_html = tmp_path / "atlas_e2e.html"
    run_build_pipeline(
        BuildOptions(
            media_path=FIXTURES / "sample_15s.mp4",
            subtitle_paths=[FIXTURES / "dirty_sample.srt"],
            output_path=out_html,
            ffmpeg_bin=_find_tool("ffmpeg"),
            ffprobe_bin=_find_tool("ffprobe"),
        )
    )
    file_url = out_html.resolve().as_uri()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # 1. Normal file:// open: 0 console errors, XSS immune, search + star + wall
        page = browser.new_page()
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(file_url, wait_until="domcontentloaded")
        assert page.locator(".cue-row").count() == 3
        assert page.locator("img[onerror]").count() == 0

        # Chinese Bigram search
        page.fill("#search-input", "编码测试")
        page.wait_for_timeout(200)
        assert page.locator(".cue-row").count() == 1
        assert page.locator("mark").count() >= 1

        # Clear search, toggle star, toggle keyframe wall, click chapter
        page.fill("#search-input", "")
        page.wait_for_timeout(200)
        assert page.locator(".cue-row").count() == 3
        page.locator(".star-btn").first.click()
        page.locator("#toggle-stars-btn").click()
        assert page.locator(".cue-row").count() == 1
        page.locator("#toggle-wall-btn").click()
        assert page.locator(".kf-card").count() >= 2
        page.locator(".chapter-item").first.click()
        assert console_errors == []
        assert page_errors == []

        # 2. Disabled localStorage simulation under file:// -> graceful degradation, 0 errors
        page2 = browser.new_page()
        p2_errors: list[str] = []
        page2.on("pageerror", lambda err: p2_errors.append(str(err)))
        page2.add_init_script(
            "Object.defineProperty(window, 'localStorage', {"
            "  get() { throw new DOMException('Blocked', 'SecurityError'); }"
            "});"
        )
        page2.goto(file_url, wait_until="domcontentloaded")
        assert not page2.locator("#storage-banner").is_hidden()
        page2.locator(".star-btn").first.click()
        assert p2_errors == []

        # 3. Direct XSS payload in AtlasDocument -> escaped JSON + pure textContent (0 execution)
        xss_html = tmp_path / "xss_e2e.html"
        xss_doc = AtlasDocument(
            doc_id="abcdef0123456789",
            title="XSS Defense Test",
            source_kind=SourceKind.LOCAL_AUDIO,
            duration_ms=2000,
            chapters=[Chapter(id=0, title="Security Check", start_ms=0, end_ms=2000, cue_ids=[0])],
            cues=[
                Cue(
                    id=0,
                    start_ms=0,
                    end_ms=2000,
                    text_primary='</script><img src=x onerror="window.__xss=1">',
                    chapter_id=0,
                )
            ],
        )
        render_html(xss_doc, output_path=xss_html)
        page3 = browser.new_page()
        page3.goto(xss_html.resolve().as_uri(), wait_until="domcontentloaded")
        assert page3.evaluate("window.__xss || 0") == 0
        assert page3.locator("img[onerror]").count() == 0
        assert "</script><img" in page3.locator("#cue-list").inner_text()
        browser.close()


def test_long_transcript_650_cues_incremental_pagination_and_chapter_jump(tmp_path: Path) -> None:
    long_html = tmp_path / "long_650.html"
    chapters = [
        Chapter(
            id=ch_idx,
            title=f"Topic Block {ch_idx + 1}",
            start_ms=ch_idx * 130_000,
            end_ms=(ch_idx + 1) * 130_000,
            cue_ids=list(range(ch_idx * 130, (ch_idx + 1) * 130)),
        )
        for ch_idx in range(5)
    ]
    cues = [
        Cue(
            id=i,
            start_ms=i * 1000,
            end_ms=i * 1000 + 800,
            text_primary=f"第 {i} 条长视频字幕 AI视频检索测试",
            chapter_id=i // 130,
        )
        for i in range(650)
    ]
    doc = AtlasDocument(
        doc_id="1122334455667788",
        title="Long 650 Cues E2E",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=650_000,
        chapters=chapters,
        cues=cues,
    )
    render_html(doc, output_path=long_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(long_html.resolve().as_uri(), wait_until="domcontentloaded")

        # Initial slice is 200 / 650; tag first DOM node to prove incremental append preserves it
        assert page.locator(".cue-row").count() == 200
        assert not page.locator("#load-more-btn").is_hidden()
        page.evaluate("document.querySelector('.cue-row').dataset.keepAlive = 'yes'")

        page.locator("#load-more-btn").click()
        assert page.locator(".cue-row").count() == 400
        assert page.evaluate("document.querySelector('.cue-row').dataset.keepAlive") == "yes"

        # Clicking Chapter 5 (cue 520) auto-expands visible limit cleanly
        page.locator(".chapter-item").nth(4).click()
        assert page.locator(".cue-row").count() == 650
        assert page.locator("#load-more-btn").is_hidden()
        assert errors == []
        browser.close()


def test_e2e_playback_sync_follow_toggle_and_shortcuts(tmp_path: Path) -> None:
    out_html = tmp_path / "sync_e2e.html"
    run_build_pipeline(
        BuildOptions(
            media_path=FIXTURES / "sample_15s.mp4",
            subtitle_paths=[FIXTURES / "dirty_sample.srt"],
            output_path=out_html,
            ffmpeg_bin=_find_tool("ffmpeg"),
            ffprobe_bin=_find_tool("ffprobe"),
        )
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # Mount local video and verify playback progress highlights cue + chapter
        page.set_input_files("#file-input", str(FIXTURES / "sample_15s.mp4"))
        page.wait_for_selector("video.media-el")
        page.evaluate(
            "() => {"
            "  const v = document.querySelector('video.media-el');"
            "  v.currentTime = 11.0;"
            "  v.dispatchEvent(new Event('seeked'));"
            "}"
        )
        page.wait_for_timeout(120)
        assert page.locator(".cue-row.active").count() == 1
        assert page.locator(".cue-row.active").get_attribute("data-cue-id") == "2"
        assert page.locator(".chapter-item.active").count() == 1

        # Scrub back to 0s (before first cue at 0.5s) -> active cue highlight clears
        page.evaluate(
            "() => {"
            "  const v = document.querySelector('video.media-el');"
            "  v.currentTime = 0.0;"
            "  v.dispatchEvent(new Event('seeked'));"
            "}"
        )
        page.wait_for_timeout(120)
        assert page.locator(".cue-row.active").count() == 0

        # Toggle follow button and keyboard shortcuts (/, Escape, ], [)
        follow_btn = page.locator("#toggle-follow-btn")
        assert "active" in (follow_btn.get_attribute("class") or "")
        follow_btn.click()
        assert "active" not in (follow_btn.get_attribute("class") or "")
        follow_btn.click()
        assert "active" in (follow_btn.get_attribute("class") or "")

        page.keyboard.press("/")
        assert page.evaluate("document.activeElement.id") == "search-input"
        page.keyboard.press("Escape")
        assert page.evaluate("document.activeElement.id") != "search-input"
        page.keyboard.press("]")
        assert page.locator("#rate-display").inner_text() == "1.25x"
        page.keyboard.press("[")
        assert page.locator("#rate-display").inner_text() == "1.00x"
        assert errors == []
        browser.close()


def test_e2e_clean_export_roundtrip_and_audit(tmp_path: Path) -> None:
    out_html = tmp_path / "export_src.html"
    run_build_pipeline(
        BuildOptions(
            media_path=FIXTURES / "sample_15s.mp4",
            subtitle_paths=[FIXTURES / "dirty_sample.srt"],
            output_path=out_html,
            ffmpeg_bin=_find_tool("ffmpeg"),
            ffprobe_bin=_find_tool("ffprobe"),
        )
    )
    exported_path = tmp_path / "exported_notes.html"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # Mount media (creates blob:), open keyframe wall, star cues, simulate ext injection
        page.set_input_files("#file-input", str(FIXTURES / "sample_15s.mp4"))
        page.wait_for_selector("video.media-el")
        page.locator("#toggle-wall-btn").click()
        page.locator(".star-btn").nth(0).click()
        page.locator(".star-btn").nth(2).click()
        page.evaluate(
            "() => {"
            "  const s = document.createElement('script');"
            "  s.src = 'https://extension.example/injected.js';"
            "  document.head.appendChild(s);"
            "}"
        )

        with page.expect_download() as dl_info:
            page.locator("#export-html-btn").click()
        dl_info.value.save_as(str(exported_path))

        exported_html = exported_path.read_text(encoding="utf-8")
        assert "blob:" not in exported_html
        assert "extension.example" not in exported_html
        assert 'id="drop-zone" class="drop-zone"></div>' in exported_html
        assert 'id="cue-list" class="cue-list"></div>' in exported_html
        assert 'id="chapter-list" class="chapter-list"></nav>' in exported_html
        assert audit_html(exported_html).doc_id != ""

        # Re-open exported HTML under file:// with localStorage blocked -> stars persist!
        page2 = browser.new_page()
        p2_errors: list[str] = []
        page2.on("pageerror", lambda err: p2_errors.append(str(err)))
        page2.add_init_script(
            "Object.defineProperty(window, 'localStorage', {"
            "  get() { throw new DOMException('Blocked', 'SecurityError'); }"
            "});"
        )
        page2.goto(exported_path.resolve().as_uri(), wait_until="domcontentloaded")
        page2.locator("#toggle-stars-btn").click()
        assert page2.locator(".cue-row").count() == 2
        page2.locator(".chapter-item").first.click()
        assert errors == []
        assert p2_errors == []
        browser.close()


def test_e2e_pending_seek_dedup_and_media_error_recovery(tmp_path: Path) -> None:
    out_html = tmp_path / "seek_race.html"
    run_build_pipeline(
        BuildOptions(
            media_path=FIXTURES / "sample_15s.mp4",
            subtitle_paths=[FIXTURES / "dirty_sample.srt"],
            output_path=out_html,
            ffmpeg_bin=_find_tool("ffmpeg"),
            ffprobe_bin=_find_tool("ffprobe"),
        )
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # Mount media and force readyState=0 before rapid multi-cue clicking
        page.set_input_files("#file-input", str(FIXTURES / "sample_15s.mp4"))
        page.wait_for_selector("video.media-el")
        seek_log = page.evaluate(
            "() => {"
            "  const v = document.querySelector('video.media-el');"
            "  let ready = 0; const seeks = [];"
            "  Object.defineProperty(v, 'readyState', { get: () => ready, configurable: true });"
            "  Object.defineProperty(v, 'currentTime', {"
            "    get: () => (seeks.length ? seeks[seeks.length - 1] : 0),"
            "    set: (val) => seeks.push(val),"
            "    configurable: true,"
            "  });"
            "  v.play = () => Promise.resolve();"
            "  const rows = document.querySelectorAll('.cue-row .cue-time');"
            "  rows[0].click(); rows[1].click(); rows[2].click();"
            "  ready = 2; v.dispatchEvent(new Event('loadedmetadata'));"
            "  v.dispatchEvent(new Event('error'));"
            "  return seeks;"
            "}"
        )
        assert len(seek_log) == 1
        assert seek_log[0] >= 10.0
        assert "无法解码" in page.locator("#player-status").inner_text()
        assert errors == []
        browser.close()
