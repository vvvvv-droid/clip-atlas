from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from clip_atlas.analyze.keyframes import (
    RawFrame,
    _chapter_anchor_timestamps,
    _thin_temporal_bursts,
    finalize_keyframes,
)
from clip_atlas.cli import _find_tool_exe
from clip_atlas.ingest.media import ingest_bundle
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, Keyframe, SourceKind
from clip_atlas.sources.local import load_local_source

NOTES_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "clip_atlas"
    / "render"
    / "templates"
    / "js"
    / "notes.js"
)
MINI_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="


def test_dual_track_monolingual_flatten_preserves_incidental_mixed_lines(tmp_path: Path) -> None:
    zh = tmp_path / "demo.zh.vtt"
    en = tmp_path / "demo.en.vtt"
    zh.write_text(
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:04.000\n"
        "[Translated by Seth Lau. Submit corrections at criblate.com]\n"
        "想象一下你偶然发现了一个电影剧本。\n\n"
        "00:00:04.100 --> 00:00:07.000\n"
        "描述了人与人工智能助手的对话。\n\n"
        "00:00:07.200 --> 00:00:10.000\n"
        "让我们一起拆解大模型原理。\n",
        encoding="utf-8",
    )
    en.write_text(
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:04.000\n"
        "[Submit subtitle corrections]\n"
        "Imagine you happen across a movie script.\n\n"
        "00:00:04.100 --> 00:00:07.000\n"
        "Describes a scene between a person and an AI.\n\n"
        "00:00:07.200 --> 00:00:10.000\n"
        "Let us unpack how large language models work.\n",
        encoding="utf-8",
    )
    parsed = ingest_bundle(load_local_source(subtitle_paths=[zh, en]))
    assert parsed.is_bilingual is True
    assert len(parsed.cues) == 3
    assert "想象一下你偶然发现了一个电影剧本。" in parsed.cues[0].text_primary
    assert parsed.cues[0].text_secondary is not None
    assert "Imagine you happen across a movie script." in parsed.cues[0].text_secondary


def test_cli_find_tool_exe_falls_back_to_venv_sibling() -> None:
    with patch("clip_atlas.cli.shutil.which", side_effect=[None, "/venv/bin/yt-dlp"]) as mock_which:
        assert _find_tool_exe("yt-dlp") == "/venv/bin/yt-dlp"
        assert mock_which.call_count == 2


def test_keyframes_temporal_burst_thinning_and_per_chapter_anchors(tmp_path: Path) -> None:
    burst = [
        RawFrame(timestamp_ms=1000, chapter_id=0, image_bytes=b"a", phash="0" * 16),
        RawFrame(timestamp_ms=1600, chapter_id=0, image_bytes=b"b", phash="1" * 16),
        RawFrame(timestamp_ms=3200, chapter_id=0, image_bytes=b"c", phash="2" * 16),
        RawFrame(timestamp_ms=3500, chapter_id=1, image_bytes=b"d", phash="3" * 16),
    ]
    thinned = _thin_temporal_bursts(burst)
    assert [f.timestamp_ms for f in thinned] == [1000, 3200, 3500]

    ch_short = Chapter(id=0, title="Short", start_ms=0, end_ms=10_000, cue_ids=[0])
    ch_med = Chapter(id=1, title="Medium", start_ms=10_000, end_ms=35_000, cue_ids=[1])
    ch_long = Chapter(id=2, title="Long", start_ms=35_000, end_ms=95_000, cue_ids=[2])
    assert _chapter_anchor_timestamps(ch_short) == [(0, 0)]
    assert _chapter_anchor_timestamps(ch_med) == [(14_000, 1)]
    assert _chapter_anchor_timestamps(ch_long) == [(39_000, 2), (65_000, 2)]

    chapters = [ch_short, ch_med]
    scene_only_ch1 = [
        RawFrame(timestamp_ms=12_000, chapter_id=1, image_bytes=b"x", phash="0" * 16),
        RawFrame(timestamp_ms=20_000, chapter_id=1, image_bytes=b"y", phash="f" * 16),
    ]
    fb_frame = RawFrame(timestamp_ms=0, chapter_id=0, image_bytes=b"z", phash="a" * 16)
    with patch(
        "clip_atlas.analyze.keyframes._fallback_uniform_frames", return_value=[fb_frame]
    ) as mock_fb:
        final = finalize_keyframes(scene_only_ch1, tmp_path / "v.mp4", chapters, 35_000)
    assert mock_fb.call_count == 1
    assert {f.chapter_id for f in final} == {0, 1}


def test_notes_js_text_notes_markdown_and_backward_compat() -> None:
    script = f"""
    const saved = {{}};
    let currentEmbedded = {{ stars: [1], notes: {{ "1": "初始批注" }} }};
    globalThis.window = {{
      localStorage: {{
        getItem: (k) => (k in saved ? saved[k] : null),
        setItem: (k, v) => {{ saved[k] = v; }},
      }},
    }};
    globalThis.document = {{
      getElementById: (id) => (
        id === "atlas-user-notes" ? {{ textContent: JSON.stringify(currentEmbedded) }} : null
      ),
    }};
    require({json.dumps(str(NOTES_JS))});
    const N = globalThis.window.ClipAtlas.notes;
    const clean = N.sanitizeNotesPayload({{
      stars: [2],
      notes: {{ "2": "  核心公式 QKV  ", "-1": "bad", "3": "   " }},
    }});
    const store = N.createNotesStore("aaaa1111bbbb2222");
    const initNote = store.getNote(1);
    store.setNote(2, "注意力机制");
    const withNote = store.getPayload();
    const doc = {{
      title: "LLM Intro",
      chapters: [{{ id: 0, title: "Attention", start_ms: 0, end_ms: 10000 }}],
      cues: [{{
        id: 2, start_ms: 5000, text_primary: "注意力", text_secondary: "Attention", chapter_id: 0,
      }}],
    }};
    const mdNotes = N.buildMarkdownSummary(doc, store);
    store.toggleStar(1); store.setNote(1, ""); store.setNote(2, "");
    const clearedReload = N.createNotesStore("aaaa1111bbbb2222").getPayload();
    const mdOutline = N.buildMarkdownSummary(doc, N.createNotesStore("aaaa1111bbbb2222"));
    console.log(JSON.stringify({{ clean, initNote, withNote, clearedReload, mdNotes, mdOutline }}));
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
    assert res["clean"] == {"stars": [2], "notes": {"2": "核心公式 QKV"}}
    assert res["initNote"] == "初始批注"
    assert res["withNote"] == {"stars": [1], "notes": {"1": "初始批注", "2": "注意力机制"}}
    assert res["clearedReload"] == {"stars": []}
    assert "> 批注\uff1a注意力机制" in res["mdNotes"]
    assert "## 章节目录" in res["mdOutline"]


def _make_v37_doc() -> AtlasDocument:
    return AtlasDocument(
        doc_id="aa11bb22cc33dd44",
        title="v3.7 Upgrade E2E",
        source_kind=SourceKind.LOCAL_VIDEO,
        duration_ms=24_000,
        is_bilingual=True,
        chapters=[
            Chapter(id=0, title="Intro Chapter", start_ms=0, end_ms=10_000, cue_ids=[0]),
            Chapter(id=1, title="Attention Chapter", start_ms=10_000, end_ms=24_000, cue_ids=[1]),
        ],
        cues=[
            Cue(
                id=0,
                start_ms=8_000,
                end_ms=12_000,
                text_primary="跨章节边界字幕",
                text_secondary="Cross-boundary cue",
                chapter_id=0,
            ),
            Cue(
                id=1,
                start_ms=12_500,
                end_ms=20_000,
                text_primary="注意力机制核心讲解",
                text_secondary="Core attention explanation",
                chapter_id=1,
            ),
        ],
        keyframes=[
            Keyframe(id=0, timestamp_ms=1_000, chapter_id=0, webp_base64=MINI_WEBP, phash="0" * 16),
            Keyframe(
                id=1, timestamp_ms=11_000, chapter_id=1, webp_base64=MINI_WEBP, phash="f" * 16
            ),
        ],
    )


def test_e2e_v37_chapter_boundary_book_mode_notes_theme_and_lang(tmp_path: Path) -> None:
    out_html = tmp_path / "v37_upgrade.html"
    exported_html_path = tmp_path / "v37_exported.html"
    doc = _make_v37_doc()
    render_html(doc, output_path=out_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # 1. Bug 2 regression: clicking ch 1 keeps ch 1 highlighted despite cue 0 overlap
        page.locator('.chapter-item[data-chapter-id="1"]').click()
        assert page.locator(".chapter-item.active").get_attribute("data-chapter-id") == "1"
        assert "Attention Chapter" in page.locator("#chapter-preview").inner_text()

        # 2. Inline personal note + chapter badge + stars/notes filter + clean export roundtrip
        page.locator(".note-btn").nth(1).click()
        page.locator(".cue-note-input").fill("关键概念: Self-Attention")
        page.locator(".cue-note-input").press("Enter")
        assert page.locator(".cue-note-box").inner_text() == "关键概念: Self-Attention"
        assert "★ 1" in page.locator('.chapter-item[data-chapter-id="1"]').inner_text()
        page.locator("#toggle-stars-btn").click()
        assert page.locator(".cue-row").count() == 1
        page.locator("#toggle-stars-btn").click()

        # 3. Book mode, Light theme, Bilingual track cycle, and Keyframe Wall
        page.locator("#toggle-mode-btn").click()
        assert page.evaluate("document.documentElement.dataset.mode") == "book"
        page.locator("#toggle-theme-btn").click()
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        page.locator("#toggle-lang-btn").click()
        assert page.evaluate("document.documentElement.dataset.lang") == "primary"
        page.locator("#toggle-wall-btn").click()
        assert page.locator("#keyframe-wall .kf-card").count() == 2

        with page.expect_download() as dl_info:
            page.locator("#export-html-btn").click()
        dl_info.value.save_as(str(exported_html_path))
        exported_html = exported_html_path.read_text(encoding="utf-8")
        assert audit_html(exported_html).doc_id == doc.doc_id
        assert '<html lang="zh-CN">' in exported_html

        page2 = browser.new_page()
        page2.add_init_script(
            "Object.defineProperty(window, 'localStorage', {"
            "  get() { throw new DOMException('Blocked', 'SecurityError'); }"
            "});"
        )
        page2.goto(exported_html_path.resolve().as_uri(), wait_until="domcontentloaded")
        assert page2.locator(".cue-note-box").inner_text() == "关键概念: Self-Attention"
        assert errors == []
        browser.close()
