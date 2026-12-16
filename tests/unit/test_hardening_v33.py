from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from PIL import Image

from clip_atlas.analyze import allocate_keyframe_budget
from clip_atlas.analyze.budget import MAX_KEYFRAMES, RawFrame, select_within_cap
from clip_atlas.analyze.keyframes import _fallback_uniform_frames
from clip_atlas.ingest.media import _extract_chapters, _try_pair_dual_tracks
from clip_atlas.render import MAX_HTML_BYTES, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v33", ROOT / "scripts" / "guard.py")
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


def _make_png(width: int, height: int, rgb: tuple[int, int, int], noisy: bool = False) -> bytes:
    img = Image.new("RGB", (width, height), color=rgb)
    if noisy:
        px = img.load()
        assert px is not None
        for y in range(0, height, 2):
            for x in range(0, width, 2):
                px[x, y] = ((x * 17 + y * 31) % 255, (x * 7 + y * 13) % 255, (x + y) % 255)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_dual_track_out_of_order_jitter_and_unsorted_container_chapters() -> None:
    primary = [
        Cue(id=2, start_ms=9000, end_ms=10_500, text_primary="第三句中文"),
        Cue(id=0, start_ms=1000, end_ms=2500, text_primary="第一句中文"),
        Cue(id=1, start_ms=5000, end_ms=6500, text_primary="第二句中文"),
    ]
    secondary = [
        Cue(id=1, start_ms=5450, end_ms=6800, text_primary="Second English line"),
        Cue(id=2, start_ms=8600, end_ms=10_200, text_primary="Third English line"),
        Cue(id=0, start_ms=1350, end_ms=2700, text_primary="First English line"),
    ]
    paired = _try_pair_dual_tracks(primary, secondary)
    assert paired is not None
    assert len(paired) == 3
    assert [c.text_primary for c in paired] == ["第一句中文", "第二句中文", "第三句中文"]
    assert [c.text_secondary for c in paired] == [
        "First English line",
        "Second English line",
        "Third English line",
    ]
    assert paired[0].end_ms == 2700

    # Large jitter beyond tolerance (>600ms) refuses false pairing
    drifted = [
        Cue(id=0, start_ms=3000, end_ms=4000, text_primary="Too far 1"),
        Cue(id=1, start_ms=7500, end_ms=8500, text_primary="Too far 2"),
    ]
    assert _try_pair_dual_tracks(primary[:2], drifted) is None

    # Unsorted container chapters normalized by (start_ms, end_ms)
    raw_chs = [
        {"start_time": 120.0, "end_time": 240.0, "tags": {"title": "Part B"}},
        {"start_time": 0.0, "end_time": 120.0, "tags": {"title": "Part A"}},
    ]
    normalized = _extract_chapters(raw_chs)
    assert [c.title for c in normalized] == ["Part A", "Part B"]


def test_extreme_chapters_uniform_sampling_and_tight_budget_convergence(tmp_path: Path) -> None:
    solid_png = _make_png(320, 180, (40, 80, 120))
    noisy_png = _make_png(320, 180, (40, 80, 120), noisy=True)
    frames = [
        RawFrame(
            timestamp_ms=i * 1000,
            chapter_id=i,
            image_bytes=noisy_png if i == 0 else solid_png,
            phash=f"{i:016x}",
            score=1.0,
        )
        for i in range(160)
    ]

    # 1. >120 chapters: uniform anchor sampling spans first (0) to last (159)
    capped = select_within_cap(frames)
    assert len(capped) == MAX_KEYFRAMES
    assert capped[0].chapter_id == 0
    assert capped[-1].chapter_id == 159

    # 2. Fallback uniform frames also span across >120 chapters instead of truncating tail
    chapters = [
        Chapter(id=i, title=f"Topic {i}", start_ms=i * 1000, end_ms=(i + 1) * 1000, cue_ids=[i])
        for i in range(160)
    ]
    fake_media = tmp_path / "long.mp4"
    fake_media.write_bytes(b"00")
    sampled_ts: list[int] = []

    def _fake_shot(_path: Path, ts_ms: int, _bin: str) -> bytes:
        sampled_ts.append(ts_ms)
        return solid_png

    with patch("clip_atlas.analyze.keyframes._extract_single_frame", side_effect=_fake_shot):
        fb = _fallback_uniform_frames(fake_media, chapters, 160_000, "ffmpeg")
    assert len(fb) == MAX_KEYFRAMES
    assert sampled_ts[0] == 0
    assert sampled_ts[-1] == 159_000

    # 3. Ultra-tight budget (<5 KB): converges <= budget & smallest-anchor fallback works
    tight_kfs = allocate_keyframe_budget(frames, budget_bytes=3000)
    wire_total = sum(len(k.webp_base64.encode("ascii")) + 160 for k in tight_kfs)
    assert 1 <= len(tight_kfs) <= 10
    assert wire_total <= 3000

    # Force first frame (noisy) to exceed budget while solid frames fit: fallback preserves 1 frame
    noisy_cost = len(allocate_keyframe_budget([frames[0]], 20_000)[0].webp_base64) + 160
    solid_cost = len(allocate_keyframe_budget([frames[1]], 20_000)[0].webp_base64) + 160
    assert solid_cost < noisy_cost
    tiny_budget = solid_cost + 20
    if tiny_budget < noisy_cost:
        fallback_one = allocate_keyframe_budget([frames[0], frames[1]], budget_bytes=tiny_budget)
        assert len(fallback_one) == 1
        assert fallback_one[0].chapter_id == 1

    # 4. Full 160-chapter HTML renders cleanly under 2.5 MB limit
    cues = [
        Cue(id=i, start_ms=i * 1000, end_ms=(i + 1) * 1000, text_primary=f"Line {i}", chapter_id=i)
        for i in range(160)
    ]
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Long 160-Chapter Lecture",
        source_kind=SourceKind.LOCAL_VIDEO,
        duration_ms=160_000,
        chapters=chapters,
        cues=cues,
        keyframes=tight_kfs,
    )
    html = render_html(doc)
    assert len(html.encode("utf-8")) <= MAX_HTML_BYTES


def _mock_dom_prelude() -> str:
    return """
const makeNode = (tag) => ({
  tagName: tag, className: '', textContent: '', dataset: {}, children: [],
  get firstChild() { return this.children[0] || null; },
  appendChild(c) {
    if (c.tagName === '#frag') this.children.push(...c.children);
    else this.children.push(c);
    return c;
  },
  removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
  setAttribute() {}, addEventListener() {},
  classList: {
    hidden: false, toggle(_k, f) { this.hidden = Boolean(f); }, add() {}, remove() {},
  },
});
const els = {
  'cue-list': makeNode('div'), 'search-stats': makeNode('div'), 'load-more-btn': makeNode('button'),
};
globalThis.document = {
  readyState: 'complete',
  getElementById: (id) => els[id] || null,
  createElement: (tag) => makeNode(tag),
  createTextNode: (t) => ({ tagName: '#text', textContent: t }),
  createDocumentFragment: () => makeNode('#frag'),
  addEventListener() {},
};"""


def test_frontend_prefix_search_unicode_highlight_and_incremental_pagination() -> None:
    search_js = (JS_DIR / "search.js").as_posix()
    views_js = (JS_DIR / "views.js").as_posix()
    player_js = (JS_DIR / "player.js").as_posix()
    notes_js = (JS_DIR / "notes.js").as_posix()
    script = (
        _mock_dom_prelude()
        + f"""
require({json.dumps(search_js)});
require({json.dumps(player_js)});
require({json.dumps(notes_js)});
require({json.dumps(views_js)});
const S = globalThis.ClipAtlas.search;
const V = globalThis.ClipAtlas.views;
const N = globalThis.ClipAtlas.notes;

// Unsorted cue IDs + live prefix + Emoji + regex metacharacters
const idx = S.buildIndex([
  {{ id: 30, text_primary: 'Learn Python architecture (a+b)*[0-9]?', text_secondary: '' }},
  {{ id: 10, text_primary: '🚀火箭发射 JavaScript 引擎', text_secondary: 'C++ Core' }},
  {{ id: 20, text_primary: 'Zero\\u200bWidth 测试', text_secondary: '' }},
]);
const prefixPyth = S.searchIndex(idx, 'pyth');
const subScript = S.searchIndex(idx, 'script');
const singleChar = S.searchIndex(idx, 'p');
const emojiHit = S.searchIndex(idx, '🚀');
const regexMeta = S.searchIndex(idx, '(a+b)*[0-9]?');
const zwHit = S.searchIndex(idx, 'zero\\u200bwidth');

// Turkish dotted I (\\u0130 -> i\\u0307) + Emoji surrogate pair highlight fidelity
const box = makeNode('div');
V.appendHighlightedText(box, '\\u0130abc 🚀 Python!', 'python');
const parts = box.children.map((c) => [c.tagName, c.textContent]);

// Incremental pagination: 450 cues -> 200 then +200 without recreating row 0
const cues = Array.from({{ length: 450 }}, (_, i) => ({{
  id: i, start_ms: i * 1000, end_ms: i * 1000 + 500, text_primary: 'Cue ' + String(i),
}}));
const store = N.createNotesStore('0123456789abcdef');
const view = V.createTranscriptView(cues, store);
view.flushDom(true);
const firstRowRef = els['cue-list'].children[0];
const countAfterPage1 = els['cue-list'].children.length;
view.state.limit += 200;
view.flushDom(false);
const sameFirstRow = els['cue-list'].children[0] === firstRowRef;
const countAfterPage2 = els['cue-list'].children.length;

console.log(JSON.stringify({{
  prefixPyth, subScript, singleChar, emojiHit, regexMeta, zwHit, parts,
  countAfterPage1, countAfterPage2, sameFirstRow,
}}));
"""
    )
    out = json.loads(_node_eval(script))
    assert out["prefixPyth"] == [30]
    assert out["subScript"] == [10]
    assert out["singleChar"] == [10, 30]
    assert out["emojiHit"] == [10]
    assert out["regexMeta"] == [30]
    assert out["zwHit"] == [20]
    assert out["parts"] == [["#text", "\u0130abc 🚀 "], ["mark", "Python"], ["#text", "!"]]
    assert out["countAfterPage1"] == 200
    assert out["countAfterPage2"] == 400
    assert out["sameFirstRow"] is True


def test_guard_v33_closes_import_tautology_and_js_arrow_loopholes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp) / "src"
        src_root.mkdir()

        # 1. Direct `from subprocess import run/Popen` & `from os import system` blocked
        bad_sub = src_root / "bad_sub.py"
        bad_sub.write_text(
            "from subprocess import Popen, run\n"
            "from os import system\n"
            "def f() -> None:\n"
            "    run(['echo', 'hi'])\n"
            "    Popen(['echo'])\n"
            "    system('echo')\n",
            encoding="utf-8",
        )
        s_errs = guard.check_py_source_file(bad_sub, src_root)
        assert any("from subprocess import Popen" in e for e in s_errs)
        assert any("from subprocess import run" in e for e in s_errs)
        assert any("from os import system" in e for e in s_errs)

        # 2. Orchestrator facade bypass via `import clip_atlas.<layer>.<submod>` & relative import
        bad_pipe = src_root / "pipeline.py"
        bad_pipe.write_text(
            "import clip_atlas.ingest.subtitles\n"
            "from .ingest.media import probe_media\n"
            "def run_it() -> None:\n"
            "    return None\n",
            encoding="utf-8",
        )
        p_errs = guard.check_py_source_file(bad_pipe, src_root)
        assert any("Facade bypass forbidden" in e for e in p_errs)
        assert any("Relative import forbidden" in e for e in p_errs)

        # 3. Lazy AI assertions: `assert x or True` and `assert len(x) >= 0` blocked
        t_root = Path(tmp) / "tests"
        t_root.mkdir()
        bad_t = t_root / "test_lazy.py"
        bad_t.write_text(
            "def test_lazy(items: list[int]) -> None:\n"
            "    assert items or True\n"
            "    assert len(items) >= 0\n",
            encoding="utf-8",
        )
        t_errs = guard.check_test_ast_file(bad_t, t_root)
        assert len([e for e in t_errs if "Dummy constant assert" in e]) == 2

    # 4. JS arrow function exceeding 60 lines blocked
    body_lines = "\n".join("    x += 1;" for _ in range(62))
    long_arrow_js = (
        f'"use strict";\nconst hugeArrow = () => {{\n  let x = 0;\n{body_lines}\n  return x;\n}};\n'
    )
    js_errs = guard.check_js_content("arrow.js", long_arrow_js)
    assert any("JS function 'hugeArrow' exceeds 60 lines" in e for e in js_errs)
