from __future__ import annotations

import ast
import importlib.util
import io
import json
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType

import pytest
from PIL import Image

from clip_atlas.analyze import allocate_keyframe_budget, segment_chapters
from clip_atlas.analyze.keyframes import (
    MAX_KEYFRAMES,
    PTS_TIME_RE,
    RawFrame,
    _select_within_cap,
)
from clip_atlas.errors import AuditError
from clip_atlas.ingest import ingest_bundle, parse_subtitle_file
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import audit_html
from clip_atlas.schema import Cue, MediaBundle, ParsedMedia, RawChapter, SourceKind
from clip_atlas.sources import load_local_source

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v31", ROOT / "scripts" / "guard.py")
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


def test_sibling_subtitle_discovery_avoids_prefix_collision(tmp_path: Path) -> None:
    vid = tmp_path / "lecture1.mp4"
    vid.write_bytes(b"fake-video-bytes")
    (tmp_path / "lecture1.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", "utf-8")
    (tmp_path / "lecture10.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nWrong\n", "utf-8")
    bundle = load_local_source(vid)
    names = [Path(p).name for p in bundle.subtitle_paths]
    assert names == ["lecture1.en.srt"]


def test_subtitles_multiline_rolling_short_vtt_and_cjk_merge(tmp_path: Path) -> None:
    vtt = tmp_path / "multi_rolling.vtt"
    vtt.write_text(
        "WEBVTT\n\n"
        "00:00.500 --> 00:02.000\n"
        "Line <00:01.000><c>Alpha</c>\n"
        "Line Beta\n\n"
        "00:02.000 --> 00:04.000\n"
        "Line Alpha\n"
        "Line Beta\n"
        "Line Gamma rolling\n\n"
        "00:04.000 --> 00:06.000\n"
        "Line Beta\n"
        "Line Gamma rolling\n"
        "Line Delta rolling\n",
        encoding="utf-8",
    )
    cues, is_bi = parse_subtitle_file(vtt)
    assert is_bi is False
    texts = [c.text_primary for c in cues]
    assert texts == ["Line Alpha Line Beta", "Line Gamma rolling", "Line Delta rolling"]

    cjk_srt = tmp_path / "cjk_overlap.srt"
    cjk_srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,050\n你好\n\n2\n00:00:01,000 --> 00:00:02,000\n世界\n",
        encoding="utf-8",
    )
    merged_cues, _ = parse_subtitle_file(cjk_srt)
    assert len(merged_cues) == 1
    assert merged_cues[0].text_primary == "你好世界"


def test_unsorted_embedded_chapters_and_overlapping_cue_durations(tmp_path: Path) -> None:
    srt = tmp_path / "overlap.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:20,000\nLong spanning banner\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\nShort nested cue\n",
        encoding="utf-8",
    )
    bundle = load_local_source(subtitle_paths=[srt], title="Overlap")
    parsed = ingest_bundle(bundle)
    assert parsed.bundle.duration_ms == 20_000
    chs, _ = segment_chapters(parsed)
    assert chs[0].end_ms == 20_000

    # Unsorted embedded chapters must be sorted and cues assigned accurately
    unsorted_bundle = MediaBundle(
        source_kind=SourceKind.LOCAL_AUDIO,
        title="Unsorted",
        duration_ms=10_000,
        embedded_chapters=[
            RawChapter(title="Second", start_ms=5000, end_ms=10_000),
            RawChapter(title="First", start_ms=0, end_ms=5000),
        ],
    )
    cues = [
        Cue(id=0, start_ms=1000, end_ms=2000, text_primary="early"),
        Cue(id=1, start_ms=6000, end_ms=7000, text_primary="late"),
    ]
    emb_chs, emb_cues = segment_chapters(ParsedMedia(bundle=unsorted_bundle, cues=cues))
    assert [c.title for c in emb_chs] == ["First", "Second"]
    assert emb_chs[0].cue_ids == [0]
    assert emb_chs[1].cue_ids == [1]
    assert [c.chapter_id for c in emb_cues] == [0, 1]


def test_keyframes_negative_pts_and_over_120_chapters_cap() -> None:
    matches = PTS_TIME_RE.findall("pts_time:-0.042 pts_time:1.250")
    assert [max(0, round(float(m) * 1000)) for m in matches] == [0, 1250]

    img = Image.new("RGB", (64, 36), color=(100, 120, 140))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw_png = buf.getvalue()

    many_frames = [
        RawFrame(
            timestamp_ms=i * 1000,
            chapter_id=i,
            image_bytes=raw_png,
            phash=f"{i:016x}",
        )
        for i in range(MAX_KEYFRAMES + 30)
    ]
    capped = _select_within_cap(many_frames)
    assert len(capped) == MAX_KEYFRAMES
    allocated = allocate_keyframe_budget(many_frames[:5], budget_bytes=2000)
    assert len(allocated) <= 5


def test_audit_html_blocks_bypass_vectors(tmp_path: Path) -> None:
    srt = tmp_path / "ok.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nClean transcript line\n", encoding="utf-8")
    out = tmp_path / "index.html"
    run_build_pipeline(BuildOptions(subtitle_paths=[srt], output_path=out, title="Audit Test"))
    good = out.read_text(encoding="utf-8")

    bypasses = [
        good.replace("</body>", '<link href="https://evil.example/a.css" rel="stylesheet"></body>'),
        good.replace("</body>", '<script src="//evil.example/a.js"></script></body>'),
        good.replace("</body>", "<script src=https://evil.example/a.js></script></body>"),
        good.replace("</body>", '<img src="https://evil.example/p.png"></body>'),
        good.replace("</style>", "body{background:url(https://evil.example/bg.png)}</style>"),
        good.replace(
            '<script id="atlas-data" type="application/json">',
            '<script id="atlas-data" type="application/json"><',
        ),
    ]
    for mutated in bypasses:
        with pytest.raises(AuditError):
            audit_html(mutated)


def test_frontend_js_url_search_and_multiterm_highlight_via_node() -> None:
    player_js = (JS_DIR / "player.js").as_posix()
    search_js = (JS_DIR / "search.js").as_posix()
    views_js = (JS_DIR / "views.js").as_posix()

    script = (
        f"require({json.dumps(player_js)});"
        f"require({json.dumps(search_js)});"
        f"require({json.dumps(views_js)});"
        "const P = globalThis.ClipAtlas.player;"
        "const S = globalThis.ClipAtlas.search;"
        "const V = globalThis.ClipAtlas.views;"
        "const u1 = P.buildExternalJumpUrl('https://example.com/v?a=1&t=5#sec', 12000);"
        "const u2 = P.buildExternalJumpUrl('javascript:alert(1)', 1000);"
        "const idx = S.buildIndex([{id:0, text_primary:'前端引擎', text_secondary:'核心算法'}]);"
        "const crossHit = S.searchIndex(idx, '擎核');"
        "const marks = [];"
        "globalThis.document = {"
        "  createTextNode: (t) => ({ type: 'text', text: t }),"
        "  createElement: (tag) => ({ type: tag, textContent: '' }),"
        "};"
        "const box = { children: [], appendChild(n) { this.children.push(n); } };"
        "V.appendHighlightedText(box, 'Python compiler and Rust engine', 'compiler engine');"
        "box.children.forEach((c) => { if (c.type === 'mark') marks.push(c.textContent); });"
        "console.log(JSON.stringify({ u1, u2, crossHit, marks }));"
    )
    out = json.loads(_node_eval(script))
    assert out["u1"] == "https://example.com/v?a=1&t=12#sec"
    assert out["u2"] is None
    assert out["crossHit"] == []
    assert out["marks"] == ["compiler", "engine"]


def test_guard_v31_consistency_and_anti_cheat_hardening() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp) / "src"
        (src_root / "sources").mkdir(parents=True)

        # 1. Zero typing.Any, eval, global, suppress(Exception), lint-bypass, >60 lines
        bad_src = src_root / "sources" / "bad.py"
        bad_src.write_text(
            "import contextlib\n"
            "import typing as t\n"
            "from typing import Any  " + "# no" + "qa: F401\n"
            "X = 1\n"
            "def f(a: t.Any) -> None:\n"
            "    global X\n"
            "    with contextlib.suppress(Exception):\n"
            "        eval('1+1')\n",
            encoding="utf-8",
        )
        errs = guard.check_py_source_file(bad_src, src_root)
        assert any("noqa" in e for e in errs)
        assert any("Any" in e for e in errs)
        assert any("global" in e for e in errs)
        assert any("suppress" in e for e in errs)
        assert any("eval()" in e for e in errs)

        # 2. Core isolation: schema.py cannot import ingest
        bad_schema = src_root / "schema.py"
        bad_schema.write_text("from clip_atlas.ingest import subtitles\n", encoding="utf-8")
        schema_errs = guard.check_py_source_file(bad_schema, src_root)
        assert any("Core isolation violation" in e for e in schema_errs)

        # 3. Layer __init__.py must define __all__
        bad_init = src_root / "sources" / "__init__.py"
        bad_init.write_text("x = 1\n", encoding="utf-8")
        init_errs = guard.check_py_source_file(bad_init, src_root)
        assert any("must define __all__" in e for e in init_errs)

        # 4. Test AST catches constant-compare assert & assertion-free tests
        tests_root = Path(tmp) / "tests"
        tests_root.mkdir()
        bad_test = tests_root / "test_slop.py"
        bad_test.write_text(
            "def test_const_cmp():\n    assert 1 == 1\n\ndef test_no_assert():\n    x = 2 + 2\n",
            encoding="utf-8",
        )
        t_errs = guard.check_test_ast_file(bad_test, tests_root)
        assert any("Dummy constant assert" in e for e in t_errs)
        assert any("Assertion-free test" in e for e in t_errs)

        # 5. Silent broad except returning constant is blocked
        tree = ast.parse("try:\n    work()\nexcept Exception:\n    return []\n")
        handler = next(n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler))
        assert guard.is_silent_except_handler(handler)

        # 6. JS DOMParser / srcdoc / document.writeln blocked
        for snippet in [
            '"use strict"; const p = new DOMParser();',
            '"use strict"; frame.srcdoc = "<b>x</b>";',
            '"use strict"; document.writeln("x");',
        ]:
            assert guard.check_js_content("bad.js", snippet)

        # 7. Proof mode-binding rejects mode=dev when nightly is required
        tree_hash = "0123456789abcdef"
        sig = guard.compute_proof_signature(tree_hash, 0, "dev", "30", "90%")
        dev_proof = (
            f"GUARD_PROOF: sha=abc1234 | code_tree={tree_hash} | dirty=0 | "
            f"mode=dev | utc=2026-12-15T06:00:00Z | tests=30 | branch_cov=90% | sig={sig}"
        )
        doc = Path(tmp) / "REPORT.md"
        doc.write_text(dev_proof, encoding="utf-8")
        mode_errs = guard.verify_proof_in_file(
            doc, expected_code_tree=tree_hash, expected_modes={"nightly", "ci-nightly"}
        )
        assert any("not allowed" in e for e in mode_errs)
