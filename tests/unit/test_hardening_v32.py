from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType

import pytest
from PIL import Image
from pydantic import ValidationError
from typer.testing import CliRunner

from clip_atlas.analyze import allocate_keyframe_budget, segment_chapters
from clip_atlas.analyze.budget import RawFrame
from clip_atlas.cli import app
from clip_atlas.errors import AuditError
from clip_atlas.ingest import decode_subtitle_bytes, ingest_bundle, parse_subtitle_file
from clip_atlas.render import MAX_HTML_BYTES, audit_html, render_html
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    Keyframe,
    MediaBundle,
    ParsedMedia,
    SourceKind,
)

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"
VALID_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v32", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def _node_eval(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return proc.stdout.strip()


def test_schema_empty_chapters_dangling_ref_and_monotonic_order() -> None:
    base = {
        "doc_id": "0123456789abcdef",
        "title": "Schema v3.2",
        "source_kind": SourceKind.LOCAL_VIDEO,
        "duration_ms": 10_000,
    }
    with pytest.raises(ValidationError):
        AtlasDocument(
            **base,
            chapters=[],
            cues=[Cue(id=0, start_ms=0, end_ms=1000, text_primary="orphan", chapter_id=5)],
        )
    with pytest.raises(ValidationError):
        AtlasDocument(
            **base,
            chapters=[
                Chapter(id=0, title="Late", start_ms=5000, end_ms=8000),
                Chapter(id=1, title="Early", start_ms=1000, end_ms=4000),
            ],
        )
    with pytest.raises(ValidationError):
        AtlasDocument(
            **base,
            chapters=[Chapter(id=0, title="All", start_ms=0, end_ms=10_000)],
            keyframes=[
                Keyframe(id=0, timestamp_ms=4000, chapter_id=0, webp_base64=VALID_WEBP),
                Keyframe(id=1, timestamp_ms=1000, chapter_id=0, webp_base64=VALID_WEBP),
            ],
        )


def test_subtitles_utf16_entities_ass_and_distant_repeat_preservation(tmp_path: Path) -> None:
    utf16_raw = "1\n00:00:00,000 --> 00:00:01,000\nUTF16 BOM 测试\n".encode("utf-16")
    assert "UTF16 BOM 测试" in decode_subtitle_bytes(utf16_raw)

    vtt = tmp_path / "entities_gap.vtt"
    vtt.write_text(
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:02.000\n"
        "<v Host>Tom &amp; Jerry&#39;s &nbsp; <span class='hi'>show</span></v>\n\n"
        "00:00:02.100 --> 00:00:03.000\n"
        "Thank you\n\n"
        "00:00:45.000 --> 00:00:46.000\n"
        "Thank you\n",
        encoding="utf-8",
    )
    cues, _ = parse_subtitle_file(vtt)
    assert [c.text_primary for c in cues] == ["Tom & Jerry's show", "Thank you", "Thank you"]
    assert cues[1].end_ms == 3000
    assert cues[2].start_ms == 45_000

    ass = tmp_path / "minimal.ass"
    ass.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, "
        "MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,<b>ASS</b> &amp; <span>字幕</span>\n",
        encoding="utf-8",
    )
    ass_cues, _ = parse_subtitle_file(ass)
    assert [c.text_primary for c in ass_cues] == ["ASS & 字幕"]


def test_dual_track_bilingual_pairing_and_disjoint_concatenation(tmp_path: Path) -> None:
    zh = tmp_path / "lec.zh.srt"
    en = tmp_path / "lec.en.srt"
    zh.write_text(
        "1\n00:00:01,000 --> 00:00:03,000\n第一句中文内容测试\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\n第二句中文内容测试\n",
        encoding="utf-8",
    )
    en.write_text(
        "1\n00:00:01,100 --> 00:00:03,200\nFirst English transcript line\n\n"
        "2\n00:00:04,050 --> 00:00:05,900\nSecond English transcript line\n",
        encoding="utf-8",
    )
    paired = ingest_bundle(
        MediaBundle(
            source_kind=SourceKind.LOCAL_AUDIO,
            title="DualTrack",
            subtitle_paths=[str(zh), str(en)],
        )
    )
    assert paired.is_bilingual is True
    assert len(paired.cues) == 2
    assert paired.cues[0].text_primary == "第一句中文内容测试"
    assert paired.cues[0].text_secondary == "First English transcript line"

    part2 = tmp_path / "part2.srt"
    part2.write_text(
        "1\n00:10:00,000 --> 00:10:03,000\nDisjoint part two transcript\n",
        encoding="utf-8",
    )
    concat = ingest_bundle(
        MediaBundle(
            source_kind=SourceKind.LOCAL_AUDIO,
            title="MultiPart",
            subtitle_paths=[str(zh), str(part2)],
        )
    )
    assert concat.is_bilingual is False
    assert len(concat.cues) == 3


def test_scene_snap_segmentation_and_anchor_preserving_budget_thinning() -> None:
    cues = [
        Cue(id=i, start_ms=i * 1000, end_ms=i * 1000 + 800, text_primary=f"steady topic line {i}")
        for i in range(6)
    ]
    bundle = MediaBundle(source_kind=SourceKind.LOCAL_VIDEO, title="SceneSnap", duration_ms=7000)
    chapters, _ = segment_chapters(
        ParsedMedia(bundle=bundle, cues=cues), scene_timestamps_ms=[3100]
    )
    assert len(chapters) >= 2

    frames: list[RawFrame] = []
    for i in range(8):
        img = Image.new("RGB", (640, 360), color=((i * 31) % 255, (i * 67) % 255, 140))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        frames.append(
            RawFrame(
                timestamp_ms=i * 1000,
                chapter_id=i // 2,
                image_bytes=buf.getvalue(),
                phash=f"{i:016x}",
            )
        )
    allocated = allocate_keyframe_budget(frames, budget_bytes=2200)
    total_wire = sum(len(k.webp_base64.encode("ascii")) + 160 for k in allocated)
    assert total_wire <= 2200
    assert allocate_keyframe_budget(frames, budget_bytes=50) == []


def test_audit_cli_oversized_invalid_utf8_schema_and_path_leaks(tmp_path: Path) -> None:
    doc = AtlasDocument(
        doc_id="abcdef0123456789",
        title="Clean Title",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=2000,
        chapters=[Chapter(id=0, title="Opening Topic", start_ms=0, end_ms=2000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=0, end_ms=2000, text_primary="Clean line", chapter_id=0)],
    )
    good_html = render_html(doc)

    for leaked in [
        good_html.replace("Clean Title", r"D:\Projects\secret\clip.mp4"),
        good_html.replace("Clean Title", "/opt/projects/secret/clip.mp4"),
        good_html.replace("</body>", '<embed src="https://evil.example/x.swf"></body>'),
        good_html.replace(
            "</body>", '<meta http-equiv="refresh" content="0;url=https://e.io"></body>'
        ),
        good_html.replace('"doc_id":"abcdef0123456789"', '"doc_id":"BAD"'),
    ]:
        with pytest.raises(AuditError):
            audit_html(leaked)

    runner = CliRunner()
    huge = tmp_path / "huge.html"
    huge.write_bytes(b"a" * (MAX_HTML_BYTES + 100))
    assert runner.invoke(app, ["audit", str(huge)]).exit_code == 4

    bad_utf8 = tmp_path / "bad_utf8.html"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x81\x82")
    assert runner.invoke(app, ["audit", str(bad_utf8)]).exit_code == 4


def test_notes_search_and_views_isomorphic_node_behavior() -> None:
    notes_js = (JS_DIR / "notes.js").as_posix()
    search_js = (JS_DIR / "search.js").as_posix()
    views_js = (JS_DIR / "views.js").as_posix()
    script = (
        f"require({json.dumps(notes_js)});"
        f"require({json.dumps(search_js)});"
        f"require({json.dumps(views_js)});"
        "const N = globalThis.ClipAtlas.notes;"
        "const S = globalThis.ClipAtlas.search;"
        "const V = globalThis.ClipAtlas.views;"
        "const store = N.createNotesStore('0123456789abcdef');"
        "const s1 = store.toggleStar(7);"
        "const s2 = store.isStarred(7);"
        "const clean = N.sanitizeNotesPayload({ stars: [3, 3, -1, 'bad', 9] });"
        "const idx = S.buildIndex(["
        "  { id: 0, text_primary: '这是 AI 视频检索架构', text_secondary: 'Fast Engine' },"
        "  { id: 1, text_primary: '版本 3.11+ 支持', text_secondary: 'C++ Core' }"
        "]);"
        "const mixedHit = S.searchIndex(idx, 'AI视频');"
        "const punctHit = S.searchIndex(idx, '++');"
        "const hlTerms = V.extractHighlightTerms('AI视频');"
        "console.log(JSON.stringify({ s1, s2, stars: clean.stars, mixedHit, punctHit, hlTerms }));"
    )
    out = json.loads(_node_eval(script))
    assert out["s1"] is True
    assert out["s2"] is True
    assert out["stars"] == [3, 9]
    assert out["mixedHit"] == [0]
    assert out["punctHit"] == [1]
    assert set(out["hlTerms"]) == {"ai", "视频"}


def test_guard_v32_new_mechanical_consistency_gates() -> None:
    # 1. JS division operator not misparsed as regex literal, Function() without new blocked
    div_js = (
        '"use strict";\n'
        "((CA) => {\n"
        "  function calc(a, b, c) { return (a / b) / c === 1; }\n"
        "  CA.calc = calc;\n"
        "})(\n"
        '  typeof window !== "undefined"\n'
        "    ? (window.ClipAtlas = window.ClipAtlas || {})\n"
        "    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})\n"
        ");\n"
    )
    assert guard.check_js_content("ok.js", div_js, require_isomorphic_iife=True) == []
    assert guard.check_js_content("bad.js", '"use strict"; Function("alert(1)")();')
    assert guard.check_js_content("bad2.js", '"use strict"; btn.onclick = () => {};')

    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp) / "src"
        (src_root / "ingest").mkdir(parents=True)
        # 2. Orchestrator facade bypass & missing subprocess timeout/encoding blocked
        bad_pipe = src_root / "pipeline.py"
        bad_pipe.write_text(
            "import subprocess\n"
            "from clip_atlas.ingest.subtitles import parse_subtitle_file\n"
            "def f() -> None:\n"
            "    subprocess.run(['echo', 'hi'])\n",
            encoding="utf-8",
        )
        p_errs = guard.check_py_source_file(bad_pipe, src_root)
        assert any("Facade bypass forbidden" in e for e in p_errs)
        assert any("missing mandatory timeout=" in e for e in p_errs)
        assert any("missing encoding='utf-8'" in e for e in p_errs)

        # 3. Container tautology & self-compare asserts blocked in tests/
        t_root = Path(tmp) / "tests"
        t_root.mkdir()
        bad_t = t_root / "test_bad.py"
        bad_t.write_text(
            "def test_taut(x: int = 1) -> None:\n    assert [1, 2] == [1, 2]\n    assert x == x\n",
            encoding="utf-8",
        )
        t_errs = guard.check_test_ast_file(bad_t, t_root)
        assert len([e for e in t_errs if "Dummy constant assert" in e]) == 2
