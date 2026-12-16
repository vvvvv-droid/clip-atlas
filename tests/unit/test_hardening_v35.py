from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import time
from pathlib import Path
from types import ModuleType

from clip_atlas.analyze.budget import RawFrame
from clip_atlas.analyze.keyframes import _dedupe_by_phash
from clip_atlas.render import render_html
from clip_atlas.render.builder import _load_render_assets
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind
from clip_atlas.sources.local import compute_bytes_fnv1a

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v35", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def test_schema_snapshot_contract() -> None:
    snap_path = ROOT / "tests" / "fixtures" / "atlas_schema.snapshot.json"
    expected = json.loads(snap_path.read_text(encoding="utf-8"))
    actual = AtlasDocument.model_json_schema()
    assert actual == expected
    assert actual["properties"]["schema_version"]["default"] == "1.1"


def test_guard_modular_split_headroom_and_orphan_scripts() -> None:
    scripts_dir = ROOT / "scripts"
    py_files = sorted(scripts_dir.rglob("*.py"))
    assert len(py_files) >= 8
    for py_file in py_files:
        lines = py_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 260, f"{py_file.name} too close to 350L cap: {len(lines)}"
    assert "scripts" in guard.CODE_TREE_TARGETS
    assert "scripts/" in guard.RED_ZONE_PREFIXES

    with tempfile.TemporaryDirectory() as tmp:
        fake_scripts = Path(tmp) / "scripts"
        (fake_scripts / "guard_checks").mkdir(parents=True)
        (fake_scripts / "guard.py").write_text(
            "from guard_checks.used import ok\n", encoding="utf-8"
        )
        (fake_scripts / "guard_checks" / "__init__.py").write_text("", encoding="utf-8")
        (fake_scripts / "guard_checks" / "used.py").write_text(
            "def ok() -> int:\n    return 1\n", encoding="utf-8"
        )
        (fake_scripts / "guard_checks" / "orphan_check.py").write_text(
            "def unused() -> int:\n    return 0\n", encoding="utf-8"
        )
        errs = guard.check_orphan_python_modules(fake_scripts, pkg_prefix="scripts")
        assert len(errs) == 1
        assert "orphan_check.py" in errs[0]


def test_phash_dedupe_native_bit_count_and_speed() -> None:
    frames = [
        RawFrame(
            timestamp_ms=i * 1000,
            chapter_id=0,
            image_bytes=b"",
            phash=f"{((i // 2) * 0x1111111111111111) & 0xFFFFFFFFFFFFFFFF:016x}",
        )
        for i in range(120)
    ]
    t0 = time.perf_counter()
    kept = _dedupe_by_phash(frames)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(kept) <= 60
    assert len(kept) >= 16
    assert elapsed_ms < 50.0


def test_render_asset_cache_and_v35_controls() -> None:
    first = _load_render_assets()
    second = _load_render_assets()
    assert first is second

    doc = AtlasDocument(
        doc_id="abcdef0123456789",
        title="v3.5 Render Test",
        source_kind=SourceKind.LOCAL_VIDEO,
        duration_ms=5000,
        chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=5000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=0, end_ms=5000, text_primary="Hello v3.5", chapter_id=0)],
    )
    html = render_html(doc)
    assert 'id="toggle-follow-btn"' in html
    assert 'id="export-html-btn"' in html


def test_frontend_v35_sync_export_fingerprint_and_search_sla(tmp_path: Path) -> None:
    sample = tmp_path / "sample_512k.bin"
    payload = bytes((i * 131 + 17) & 0xFF for i in range(512 * 1024))
    sample.write_bytes(payload)
    expected_fp = compute_bytes_fnv1a(payload, file_size=len(payload))

    script = f"""
    globalThis.ClipAtlas = {{}};
    const fs = require('fs');
    require({json.dumps(str(JS_DIR / "fingerprint.js"))});
    require({json.dumps(str(JS_DIR / "search.js"))});
    require({json.dumps(str(JS_DIR / "notes.js"))});
    require({json.dumps(str(JS_DIR / "views.js"))});
    const CA = globalThis.ClipAtlas;

    const buf = fs.readFileSync({json.dumps(str(sample))});
    const u8 = new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
    const fp = CA.fingerprint.computeBytesFnv1a(u8, u8.length);
    if (fp !== {json.dumps(expected_fp)}) throw new Error('FP mismatch: ' + fp);

    const cues = [
      {{ id: 0, start_ms: 1000, end_ms: 2000, text_primary: 'a', chapter_id: 0 }},
      {{ id: 1, start_ms: 3000, end_ms: 4000, text_primary: 'b', chapter_id: 0 }},
      {{ id: 2, start_ms: 5000, end_ms: 7000, text_primary: 'c', chapter_id: 1 }},
    ];
    const checks = [
      [0, -1], [999, -1], [1000, 0], [1500, 0], [2500, 0], [3500, 1], [6999, 2], [9000, 2]
    ];
    for (const [ms, want] of checks) {{
      const got = CA.views.findActiveCueIndex(cues, ms);
      if (got !== want) throw new Error('Binary search failed at ' + ms + ': ' + got);
    }}
    if (CA.views.findActiveCueIndex([], 1000) !== -1) throw new Error('Empty cues failed');

    const many = Array.from({{ length: 10000 }}, (_, i) => ({{
      id: i, start_ms: i * 1000, end_ms: (i + 1) * 1000,
      text_primary: 'Python performance benchmark cue ' + i, text_secondary: '性能优化测试'
    }}));
    const t0 = performance.now();
    const idx = CA.search.buildIndex(many);
    const buildMs = performance.now() - t0;
    const hits = CA.search.searchIndex(idx, '性能 9999');
    if (hits.length !== 1 || hits[0] !== 9999) throw new Error('Search hit mismatch');
    if (buildMs > 150) throw new Error('Search buildIndex too slow: ' + buildMs);

    const store = CA.notes.createNotesStore('d1');
    store.toggleStar(1);
    store.toggleStar(5);
    const p = store.getPayload();
    if (p.stars.length !== 2 || !p.stars.includes(1) || !p.stars.includes(5)) {{
      throw new Error('Notes payload mismatch');
    }}
    const exported = CA.notes.exportAnnotatedHtml(store, 'out.html');
    if (exported !== '{{"stars":[1,5]}}') throw new Error('Export mismatch: ' + exported);
    const fakeStore = {{ getPayload: () => ({{ raw: '</script>&' }}) }};
    const xssExport = CA.notes.exportAnnotatedHtml(fakeStore);
    if (xssExport.includes('<') || xssExport.includes('>') || xssExport.includes('&')) {{
      throw new Error('Unsafe export JSON: ' + xssExport);
    }}
    console.log(JSON.stringify({{ fp, buildMs: Math.round(buildMs * 10) / 10 }}));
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
    result = json.loads(proc.stdout.strip())
    assert result["fp"] == expected_fp
    assert result["buildMs"] < 150.0


def test_hard_mechanical_constraints_block_violations(tmp_path: Path) -> None:
    assert guard.check_docs_and_skills_sync() == []
    assert guard.check_frontend_ux_and_perf_contracts() == []

    bloated = tmp_path / "bloated_guard.py"
    bloated.write_text("\n".join(f"x_{i} = {i}" for i in range(265)) + "\n", encoding="utf-8")
    b_errs = guard._check_guard_self(bloated)
    assert any("Guard module ceiling exceeded" in e for e in b_errs)

    stale_repo = tmp_path / "stale_repo"
    (stale_repo / "skills" / "dayshift").mkdir(parents=True)
    (stale_repo / "AGENTS.md").write_text(
        "code_tree = sha256(HEAD:scripts/guard.py) and mypy src tests scripts/guard.py\n",
        encoding="utf-8",
    )
    (stale_repo / "skills" / "dayshift" / "SKILL.md").write_text(
        "Scope: `src/` + `tests/` + `scripts/guard.py`\n",
        encoding="utf-8",
    )
    s_errs = guard.check_docs_and_skills_sync(stale_repo)
    assert any("HEAD:scripts" in e for e in s_errs)
    assert any("mypy src tests scripts" in e for e in s_errs)
    assert any("Missing golden schema snapshot" in e for e in s_errs)
