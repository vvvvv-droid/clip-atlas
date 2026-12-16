from __future__ import annotations

import shutil
from pathlib import Path

from playwright.sync_api import sync_playwright

from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import render_html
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
