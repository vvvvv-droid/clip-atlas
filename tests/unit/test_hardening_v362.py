from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

from clip_atlas.errors import AuditError
from clip_atlas.ingest import parse_subtitle_file, probe_media
from clip_atlas.ingest.media import _extract_chapters, _parse_duration_ms, _parse_fps
from clip_atlas.render import audit_html, render_html
from clip_atlas.render.builder import _MarkupSafetyParser
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind

ROOT = Path(__file__).resolve().parents[2]
NOTES_JS = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js" / "notes.js"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v362", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def _clean_doc_html() -> str:
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="v3.6.2 Audit Fixture",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[
            Cue(
                id=0,
                start_ms=0,
                end_ms=4000,
                text_primary="Clean transcript line",
                chapter_id=0,
            )
        ],
    )
    return render_html(doc)


def test_audit_html_v362_markup_stack_xss_and_padded_chapters() -> None:
    html = _clean_doc_html()
    assert audit_html(html).doc_id == "0123456789abcdef"

    # 1. Tag-stack bypasses (unmatched, mismatched, unclosed, nested)
    unbalanced_variants = [
        html.replace("</body>", "</script><script>alert(1)</body>"),
        html.replace("</body>", "<script></style></body>"),
        html.replace("</body>", "<script>alert(1)</body>"),
        html.replace("</body>", '<script>"use strict";alert(1)</body>'),
        html.replace("</body>", "<style>body{color:red}</body>"),
        html.replace("</body>", "</script></body>"),
        html.replace("</body>", "</style></body>"),
        html.replace('<script id="atlas-data"', '<script>"use strict";<script id="atlas-data"'),
    ]
    for mutated in unbalanced_variants:
        with pytest.raises(AuditError):
            audit_html(mutated)

    # Direct parser mismatch exercises open_blocks[-1] != tag branch
    parser = _MarkupSafetyParser()
    parser.handle_starttag("script", [])
    with pytest.raises(AuditError, match="Unmatched closing </style>"):
        parser.handle_endtag("style")

    # 2. Entity-encoded active URIs and quoted '>' event handler attributes
    bad_fragments = [
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<a href="javascript&colon;alert(1)">x</a>',
        '<a href="&#x6a;avascript&#x3a;alert(1)">x</a>',
        '<a href="java\tscript:alert(1)">x</a>',
        '<img src="&#100;ata:text/html,<b>x</b>">',
        '<div title="x>y" onclick="alert(1)">x</div>',
        "<div title='x>y' onmouseover='alert(1)'>x</div>",
        '<svg><a xlink:href="javascript:alert(1)">x</a></svg>',
        '<form action="javascript:alert(1)"><button>x</button></form>',
    ]
    for fragment in bad_fragments:
        with pytest.raises(AuditError):
            audit_html(html.replace("</body>", fragment + "</body>"))

    # 3. Safe URIs and boolean URI attrs remain valid
    safe_fragments = [
        '<a href="https://example.com/?a=1&amp;b=2">ok</a>',
        '<a href="docs/readme.html">ok</a>',
        '<img src="data:image/png;base64,AAAA">',
        "<a href>ok</a>",
    ]
    for fragment in safe_fragments:
        mutated = html.replace("</body>", fragment + "</body>")
        assert audit_html(mutated).doc_id == "0123456789abcdef"

    # 4. Whitespace-padded meaningful titles pass; blank/generic titles fail
    padded_named = html.replace('"title":"Intro"', '"title":"  Intro  "')
    assert audit_html(padded_named).doc_id == "0123456789abcdef"
    for bad_title in ("  Chapter 1  ", "\tSection 2\n", "   "):
        mutated = html.replace('"title":"Intro"', '"title":' + json.dumps(bad_title))
        with pytest.raises(AuditError):
            audit_html(mutated)


def test_notes_v362_embedded_sig_dual_scenarios_and_clean_export() -> None:
    script = f"""
    let currentEmbedded = {{ stars: [2, 5] }};
    let throwStorage = false;
    const saved = {{}};
    globalThis.window = {{
      localStorage: {{
        getItem: (k) => {{
          if (throwStorage) throw new Error("blocked");
          return k in saved ? saved[k] : null;
        }},
        setItem: (k, v) => {{
          if (throwStorage) throw new Error("blocked");
          saved[k] = v;
        }},
      }},
    }};
    globalThis.document = {{
      getElementById: (id) => (
        id === "atlas-user-notes" ? {{ textContent: JSON.stringify(currentEmbedded) }} : null
      ),
    }};
    require({json.dumps(str(NOTES_JS))});
    const N = globalThis.window.ClipAtlas.notes;
    const docId = "0123456789abcdef";
    const key = "clip_atlas::" + docId + "::notes";

    // Scenario A1: Legacy empty localStorage (no embeddedSig) absorbs imported [2, 5]
    saved[key] = JSON.stringify({{ stars: [] }});
    const a1 = N.createNotesStore(docId).getPayload();

    // Scenario A2: Stale signature empty localStorage absorbs new imported [2, 5]
    saved[key] = JSON.stringify({{ stars: [], embeddedSig: "9" }});
    const a2 = N.createNotesStore(docId).getPayload();

    // Scenario B: User clears all stars on current HTML -> reload stays empty
    delete saved[key];
    currentEmbedded = {{ stars: [1, 5] }};
    const b1 = N.createNotesStore(docId);
    b1.toggleStar(1);
    b1.toggleStar(5);
    const bAfterClear = b1.getPayload();
    const bReloaded = N.createNotesStore(docId).getPayload();

    // Scenario B2: Degraded memoryStore mode keeps explicit clear on reload
    throwStorage = true;
    currentEmbedded = {{ stars: [2] }};
    const mem1 = N.createNotesStore("fedcba9876543210");
    mem1.toggleStar(2);
    const memReloaded = N.createNotesStore("fedcba9876543210").getPayload();

    // Scenario C: Exported JSON is pure {{ stars: [...] }} without embeddedSig
    throwStorage = false;
    currentEmbedded = {{ stars: [2, 5] }};
    delete saved[key];
    const cStore = N.createNotesStore("1111222233334444");
    cStore.toggleStar(7);
    const exportedJson = N.exportAnnotatedHtml(cStore);
    console.log(JSON.stringify({{
      a1, a2, bAfterClear, bReloaded, memReloaded, exportedObj: JSON.parse(exportedJson),
    }}));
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
    assert res["a1"] == {"stars": [2, 5]}
    assert res["a2"] == {"stars": [2, 5]}
    assert res["bAfterClear"] == {"stars": []}
    assert res["bReloaded"] == {"stars": []}
    assert res["memReloaded"] == {"stars": []}
    assert res["exportedObj"] == {"stars": [2, 5, 7]}
    assert "embeddedSig" not in res["exportedObj"]


def test_media_v362_bool_rejection_bounds_and_null_chapter_end() -> None:
    # 1. FPS overflow & MAX_FPS upper bound
    assert _parse_fps("1e308/1e-308") is None
    assert _parse_fps("2000/1") is None
    assert _parse_fps("1e308/1e308") == 1.0
    assert _parse_fps("1e308") is None
    assert _parse_fps("2000") is None
    assert _parse_fps("29.97") == 29.97
    assert _parse_fps("0") is None
    assert _parse_fps("bad") is None

    # 2. Duration bool rejection, negative, overflow & MAX_DURATION_MS bound
    assert _parse_duration_ms(True) == 0
    assert _parse_duration_ms(False) == 0
    assert _parse_duration_ms(None) == 0
    assert _parse_duration_ms("bad") == 0
    assert _parse_duration_ms("-5") == 0
    assert _parse_duration_ms("inf") == 0
    assert _parse_duration_ms("1e308") == 0
    assert _parse_duration_ms(1e308) == 0
    assert _parse_duration_ms("1e300") == 0
    assert _parse_duration_ms("4000000") == 0
    assert _parse_duration_ms("12.5") == 12500

    # 3. Chapters: reject bool/non-num/overflow/over-bound; retain explicit end_time: None
    chapters = _extract_chapters(
        [
            {"start_time": True, "end_time": 1.0},
            {"start_time": 0.0, "end_time": False},
            {"start_time": None, "end_time": 1.0},
            {"start_time": 0.0, "end_time": []},
            {"start_time": "bad", "end_time": "1.0"},
            {"start_time": "0.0", "end_time": "1e308"},
            {"start_time": "0.0", "end_time": "4000000"},
            {"start_time": "2.0", "end_time": None, "tags": {"title": "Point Marker"}},
            {"start_time": "0.0", "end_time": "2.5", "tags": {"title": "Safe"}},
        ]
    )
    assert [(ch.title, ch.start_ms, ch.end_ms) for ch in chapters] == [
        ("Safe", 0, 2500),
        ("Point Marker", 2000, 2000),
    ]

    # 4. End-to-end probe_media overflow guard
    payload = {
        "format": {"duration": "1e308"},
        "streams": [
            {"codec_type": "video", "avg_frame_rate": "1e308/1e-308", "r_frame_rate": "0/0"}
        ],
        "chapters": [{"start_time": "1e308", "end_time": "1e308"}],
    }
    proc = subprocess.CompletedProcess(["ffprobe"], 0, json.dumps(payload), "")
    with (
        patch("clip_atlas.ingest.media._resolve_binary", return_value="ffprobe"),
        patch("clip_atlas.ingest.media.subprocess.run", return_value=proc),
    ):
        result = probe_media(Path("overflow.mp4"))
    assert result.duration_ms == 0
    assert result.fps is None
    assert result.has_video is True
    assert result.chapters == []


def test_subtitles_v362_ass_hard_space_and_cr_only_endings(tmp_path: Path) -> None:
    ass = tmp_path / "hard_space.ass"
    ass.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\\hWorld\n",
        encoding="utf-8",
    )
    ass_cues, _ = parse_subtitle_file(ass)
    assert [c.text_primary for c in ass_cues] == ["Hello World"]

    cr_srt = tmp_path / "cr_hard_space.srt"
    cr_srt.write_bytes(b"1\r00:00:00,500 --> 00:00:02,000\rHello\\hWorld\rLine2\r")
    cues, is_bilingual = parse_subtitle_file(cr_srt)
    assert is_bilingual is False
    assert len(cues) == 1
    assert cues[0].start_ms == 500
    assert cues[0].end_ms == 2000
    assert cues[0].text_primary == "Hello World Line2"


def test_hermes_v362_config_v12_contracts_skill_and_env_overrides(tmp_path: Path) -> None:
    # 1. Positive contract check & repo_sync.py size budget
    assert guard.check_hermes_vps_boundaries(ROOT) == []
    repo_sync_lines = len(
        (ROOT / "scripts" / "guard_checks" / "repo_sync.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert repo_sync_lines <= 260

    # 2. Negative contract checks: removing _config_version: 12 from either template fails guard
    for target_name in (
        "profile-deepseek-fixer.config.yaml",
        "profile-glm-auditor.config.yaml",
    ):
        fake_repo = tmp_path / f"repo_{target_name}"
        shutil.copytree(ROOT / "vps", fake_repo / "vps")
        cfg = fake_repo / "vps" / target_name
        cfg.write_text(
            cfg.read_text(encoding="utf-8").replace("_config_version: 12", "# stripped"),
            encoding="utf-8",
        )
        errs = guard.check_hermes_vps_boundaries(fake_repo)
        assert any(target_name in e and "_config_version: 12" in e for e in errs)

    # 3. Nightly fixer skill contains all 3 v3.6.2 iron rules
    skill_text = (ROOT / "skills" / "clip-atlas-nightly-fixer" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "Never Regress Verified Historical Fixes" in skill_text
    assert ".venv/bin/ruff check --fix . && .venv/bin/ruff format ." in skill_text
    assert "Never Hand-Copy `GUARD_PROOF` Into `session1_notes.md`" in skill_text

    # 4. Real setup-vps.sh Python generator preserves .env overrides for flash models + v12 header
    setup_sh = (ROOT / "vps" / "setup-vps.sh").read_text(encoding="utf-8")
    py_snippet = setup_sh.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    ds_out = tmp_path / "ds_profile"
    glm_out = tmp_path / "glm_profile"
    ds_out.mkdir()
    glm_out.mkdir()
    env = dict(os.environ)
    env["DEEPSEEK_MODEL"] = "deepseek-flash"
    env["GLM_MODEL"] = "glm-5.3-flash"
    env["GLM_BASE_URL"] = "https://open.bigmodel.cn/api/paas/v4"
    env.pop("GLM_PROVIDER", None)
    subprocess.run(
        [sys.executable, "-", str(ROOT / "vps"), "/srv/shared-skills", str(ds_out), str(glm_out)],
        input=py_snippet,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
        check=True,
    )
    ds_cfg = (ds_out / "config.yaml").read_text(encoding="utf-8")
    glm_cfg = (glm_out / "config.yaml").read_text(encoding="utf-8")
    assert ds_cfg.startswith("_config_version: 12\n")
    assert 'default: "deepseek-flash"' in ds_cfg
    assert '"/srv/shared-skills"' in ds_cfg
    assert glm_cfg.startswith("_config_version: 12\n")
    assert 'provider: "custom"' in glm_cfg
    assert 'base_url: "https://open.bigmodel.cn/api/paas/v4"' in glm_cfg
    assert 'default: "glm-5.3-flash"' in glm_cfg
    assert '"/srv/shared-skills"' in glm_cfg
