from __future__ import annotations

import importlib.util
import tempfile
from pathlib import Path
from types import ModuleType

import pytest

from clip_atlas.analyze.budget import MAX_HTML_BYTES_DEFAULT, uniform_sample_indices
from clip_atlas.cli import SUBTITLE_EXTS as CLI_SUBTITLE_EXTS
from clip_atlas.errors import AuditError
from clip_atlas.render import MAX_HTML_BYTES, audit_html, render_html
from clip_atlas.schema import (
    MAX_HTML_BYTES as SCHEMA_MAX_HTML_BYTES,
)
from clip_atlas.schema import (
    SUBTITLE_EXTS as SCHEMA_SUBTITLE_EXTS,
)
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    SourceKind,
)
from clip_atlas.sources.local import SUBTITLE_EXTS as LOCAL_SUBTITLE_EXTS

ROOT = Path(__file__).resolve().parents[2]


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v34", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def test_ssot_constants_and_uniform_sample_indices() -> None:
    assert SCHEMA_MAX_HTML_BYTES == MAX_HTML_BYTES == MAX_HTML_BYTES_DEFAULT
    assert SCHEMA_SUBTITLE_EXTS == LOCAL_SUBTITLE_EXTS == CLI_SUBTITLE_EXTS
    assert uniform_sample_indices(0, 5) == []
    assert uniform_sample_indices(5, 0) == []
    assert uniform_sample_indices(5, 10) == [0, 1, 2, 3, 4]
    assert uniform_sample_indices(10, 1) == [0]
    sampled = uniform_sample_indices(160, 120)
    assert len(sampled) == 120
    assert sampled[0] == 0
    assert sampled[-1] == 159


def test_audit_html_css_url_in_transcript_no_false_positive_and_posix_windows_leaks() -> None:
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="CSS Tutorial Lesson",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="CSS Backgrounds", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[
            Cue(
                id=0,
                start_ms=0,
                end_ms=4000,
                text_primary=(
                    "Use background: url(https://cdn.example.com/bg.png) or "
                    "@import url(https://fonts.example.com/a.css);"
                ),
                chapter_id=0,
            )
        ],
    )
    html = render_html(doc)
    assert audit_html(html).doc_id == doc.doc_id

    for leaked in [
        html.replace("CSS Tutorial Lesson", "C:/Users/alice/Videos/lecture.mp4"),
        html.replace("CSS Tutorial Lesson", "/Volumes/ExternalSSD/raw/clip.mp4"),
        html.replace(
            "</body>", "<style>body{background:url(https://evil.example/x.png)}</style></body>"
        ),
    ]:
        with pytest.raises(AuditError):
            audit_html(leaked)


def test_guard_v34_template_literal_js_contracts_and_orphan_py_modules() -> None:
    # 1. Template literal ${...} must NOT hide eval() or innerHTML XSS
    tpl_eval = '"use strict"; const x = `hi ${eval("1")}`;'
    tpl_xss = '"use strict"; const y = `ok ${node.innerHTML = "<b>x</b>"}`;'
    assert any(
        "Forbidden dynamic JS execution" in e for e in guard.check_js_content("t1.js", tpl_eval)
    )
    assert any("innerHTML" in e for e in guard.check_js_content("t2.js", tpl_xss))

    # 2. JS cross-module API contract check catches renamed/missing exports
    js_ok = {
        "player.js": '"use strict"; ((CA) => { CA.player = { seekTo }; })(window.ClipAtlas);',
        "views.js": '"use strict"; ((CA) => { CA.player.seekTo(0); })(window.ClipAtlas);',
    }
    assert guard.check_js_module_contracts(js_ok) == []

    js_broken = {
        "player.js": '"use strict"; ((CA) => { CA.player = { seekTo }; })(window.ClipAtlas);',
        "views.js": (
            '"use strict"; ((CA) => { CA.player.jumpTo(0); CA.ghost.run(); })(window.ClipAtlas);'
        ),
    }
    c_errs = guard.check_js_module_contracts(js_broken)
    assert any("CA.player.jumpTo" in e for e in c_errs)
    assert any("CA.ghost" in e for e in c_errs)

    # 3. Orphan Python module under src/clip_atlas/<layer>/ is blocked
    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp) / "clip_atlas"
        (src_root / "analyze").mkdir(parents=True)
        (src_root / "analyze" / "__init__.py").write_text(
            "from clip_atlas.analyze.used import run_used\n__all__ = ['run_used']\n",
            encoding="utf-8",
        )
        (src_root / "analyze" / "used.py").write_text(
            "def run_used() -> int:\n    return 1\n",
            encoding="utf-8",
        )
        (src_root / "analyze" / "orphan_legacy.py").write_text(
            "def dead() -> int:\n    return 0\n",
            encoding="utf-8",
        )
        o_errs = guard.check_orphan_python_modules(src_root)
        assert len(o_errs) == 1
        assert "orphan_legacy.py" in o_errs[0]
