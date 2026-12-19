from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from clip_atlas.analyze import TEMPLATE_OVERHEAD_ESTIMATE
from clip_atlas.analyze.budget import RawFrame
from clip_atlas.analyze.keyframes import _dedupe_by_phash, finalize_keyframes, resolve_ffmpeg
from clip_atlas.analyze.segmenter import segment_chapters
from clip_atlas.cli import _probe_tool, app
from clip_atlas.errors import AuditError, InputError
from clip_atlas.ingest.media import (
    _extract_chapters,
    _extract_video_fps,
    _parse_duration_ms,
    _parse_fps,
    _resolve_binary,
    ingest_bundle,
)
from clip_atlas.ingest.subtitles import decode_subtitle_bytes
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    MediaBundle,
    ParsedMedia,
    RawChapter,
    SourceKind,
)
from clip_atlas.sources import load_local_source

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates"
JS_DIR = TEMPLATES_DIR / "js"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_v36", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def test_backend_v36_edge_cases_and_overhead_budget(tmp_path: Path) -> None:
    # 1. Duplicate subtitle paths deduplicate so single track never self-pairs as bilingual
    srt = tmp_path / "dup.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
    bundle = load_local_source(subtitle_paths=[srt, srt])
    assert len(bundle.subtitle_paths) == 1

    # 2. Non-finite ffprobe values never trigger OverflowError
    assert _parse_fps("inf") is None
    assert _parse_fps("inf/1") is None
    assert _parse_fps("nan/1") is None
    assert _parse_duration_ms("inf") == 0
    assert _parse_duration_ms(None) == 0
    assert _parse_duration_ms("not-a-num") == 0
    assert _extract_chapters([{"start_time": "inf", "end_time": "5.0"}]) == []

    # 3. Corrupt BOM & BOM-only subtitle files handled cleanly without unhandled UnicodeDecodeError
    assert decode_subtitle_bytes(b"\xef\xbb\xbfhello").startswith("hello")
    assert len(decode_subtitle_bytes(b"\xef\xbb\xbf\xff\xfehello")) >= 5
    with pytest.raises(InputError, match="empty"):
        decode_subtitle_bytes(b"\xef\xbb\xbf   \n\t ")

    # 4. Empty / non-hex phash never crashes _dedupe_by_phash
    frames = [
        RawFrame(timestamp_ms=0, chapter_id=0, image_bytes=b"", phash=""),
        RawFrame(timestamp_ms=1000, chapter_id=0, image_bytes=b"", phash="0" * 16),
    ]
    assert len(_dedupe_by_phash(frames)) == 2

    # 5. Template overhead estimate strictly exceeds live template bundle bytes
    tpl_bytes = sum(p.stat().st_size for p in TEMPLATES_DIR.rglob("*") if p.is_file())
    assert tpl_bytes < TEMPLATE_OVERHEAD_ESTIMATE

    # 6. cli._probe_tool survives TimeoutExpired / OSError and missing binary cleanly
    with (
        patch("clip_atlas.cli.shutil.which", return_value="/usr/bin/fake"),
        patch("clip_atlas.cli.subprocess.run", side_effect=OSError("boom")),
    ):
        assert _probe_tool("fake") == "ERROR"
    with patch("clip_atlas.cli.shutil.which", return_value=None):
        assert _probe_tool("definitely-missing-tool") == "MISSING"

    # 7. attached_pic cover art skipped & identical dual sibling tracks deduplicated (M6/M7)
    has_vid, fps = _extract_video_fps(
        [{"codec_type": "video", "disposition": {"attached_pic": 1}, "avg_frame_rate": "90000/1"}]
    )
    assert has_vid is False
    assert fps is None
    vtt = tmp_path / "dup.vtt"
    vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n", encoding="utf-8")
    parsed_dup = ingest_bundle(load_local_source(subtitle_paths=[srt, vtt]))
    assert parsed_dup.is_bilingual is False
    assert len(parsed_dup.cues) == 1

    # 8. Generic embedded chapter titles ("Chapter 1") upgrade from subtitle text (H6)
    gen_bundle = MediaBundle(
        source_kind=SourceKind.LOCAL_AUDIO,
        title="Generic",
        duration_ms=5000,
        embedded_chapters=[RawChapter(title="Chapter 1", start_ms=0, end_ms=5000)],
    )
    chs, _ = segment_chapters(
        ParsedMedia(
            bundle=gen_bundle,
            cues=[Cue(id=0, start_ms=0, end_ms=4000, text_primary="Real Topic Overview")],
        )
    )
    assert chs[0].title == "Real Topic Overview"

    # 9. finalize_keyframes always returns monotonic timestamps (H7)
    unsorted = [
        RawFrame(timestamp_ms=3000, chapter_id=0, image_bytes=b"", phash="0" * 16),
        RawFrame(timestamp_ms=1000, chapter_id=0, image_bytes=b"", phash="f" * 16),
    ]
    ordered = finalize_keyframes(unsorted, tmp_path / "x.mp4", chs, 5000)
    assert [f.timestamp_ms for f in ordered] == [1000, 3000]


def test_audit_html_v36_user_notes_xss_and_single_segment_paths() -> None:
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Security Audit Test",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Audit Intro", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=0, end_ms=4000, text_primary="Clean text", chapter_id=0)],
    )
    html = render_html(doc)
    assert audit_html(html).doc_id == doc.doc_id

    # Missing atlas-user-notes block is tolerated (optional block)
    without_notes = html.replace(
        '<script id="atlas-user-notes" type="application/json">{}</script>', ""
    )
    assert audit_html(without_notes).doc_id == doc.doc_id

    notes_tag = '<script id="atlas-user-notes" type="application/json">{}</script>'
    notes_pfx = '<script id="atlas-user-notes" type="application/json">'
    bad_variants = [
        html.replace(notes_tag, notes_tag + notes_tag),
        html.replace(notes_tag, notes_pfx + '{"x":"<"}</script>'),
        html.replace(notes_tag, notes_pfx + "{bad}</script>"),
        html.replace(notes_tag, notes_pfx + "[1,2]</script>"),
        html.replace("</body>", '<div onclick="alert(1)">x</div></body>'),
        html.replace("</body>", '<a href="javascript:alert(1)">x</a></body>'),
        html.replace("</body>", '<iframe src="data:text/html,<b>x</b>"></iframe></body>'),
        html.replace("</body>", '<img src="data:image/svg+xml,<svg/>"></body>'),
        html.replace("</body>", "<script>alert(1)</script></body>"),
        html.replace("</body>", '<script onload="alert(1)">"use strict";</script></body>'),
        html.replace("Security Audit Test", "/" + "tmp/secret.mp4"),
        html.replace("Security Audit Test", "/etc/passwd"),
    ]
    for bad in bad_variants:
        with pytest.raises(AuditError):
            audit_html(bad)


def test_frontend_v36_unicode_highlight_nan_timestamp_and_export_escaping() -> None:
    script = f"""
    globalThis.ClipAtlas = {{}};
    require({json.dumps(str(JS_DIR / "search.js"))});
    require({json.dumps(str(JS_DIR / "player.js"))});
    require({json.dumps(str(JS_DIR / "notes.js"))});
    const CA = globalThis.ClipAtlas;

    // 1. Variable-length lowercasing ('İ' -> 'i\\u0307') never emits empty <mark>
    const spans = CA.search.findHighlightSpans('İstanbul', 'i');
    const joined = spans.map((s) => s.text).join('');
    if (joined !== 'İstanbul') throw new Error('Corrupted text: ' + joined);
    if (spans.some((s) => s.mark && s.text.length === 0)) throw new Error('Empty mark span');
    if (!spans.some((s) => s.mark && s.text === 'İ')) throw new Error('Missing İ highlight');

    // 2. Non-finite timestamps always format cleanly as 00:00
    for (const bad of [NaN, Infinity, -Infinity, -100, undefined]) {{
      const ts = CA.player.formatTimestamp(bad);
      if (ts !== '00:00') throw new Error('Bad timestamp: ' + ts);
    }}

    // 3. Export JSON escapes &, <, >, U+2028, U+2029
    const fakeStore = {{ getPayload: () => ({{ raw: '</script>&\\u2028\\u2029' }}) }};
    const out = CA.notes.exportAnnotatedHtml(fakeStore);
    const badChars = ['<', '>', '&', '\\u2028', '\\u2029'];
    if (badChars.some((ch) => out.includes(ch))) {{
      throw new Error('Unescaped export payload: ' + out);
    }}
    console.log('OK');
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
    assert proc.stdout.strip() == "OK"


def test_hermes_guard_v36_adversarial_bypasses(tmp_path: Path) -> None:
    # 1. Nested template, regex-in-template, bracket & Reflect JS bypasses blocked
    js_attacks = [
        '"use strict"; const a = `${`inner ${eval("1")}`}`;',
        '"use strict"; const b = `${/* c */ el.innerHTML = "x"}`;',
        '"use strict"; const r = `${s.replace(/}/g, "") + eval("1")}`;',
        '"use strict"; el["innerHTML"] = "<b>x</b>";',
        '"use strict"; window["eval"]("1");',
        '"use strict"; el.setAttribute("srcdoc", "<script>1</script>");',
        '"use strict"; Reflect.construct(Function, ["return 1"]);',
        '"use strict"; document.open();',
    ]
    for payload in js_attacks:
        assert len(guard.check_js_content("attack.js", payload)) > 0, payload

    # 2. Python aliased subprocess/os/importlib, kwarg import, shell=1 & builtins.Exception
    src_root = tmp_path / "clip_atlas"
    (src_root / "analyze").mkdir(parents=True)
    py_attacks = [
        (
            "analyze/alias_popen.py",
            "import subprocess as sp\ndef f() -> None:\n    sp.Popen(['ls'])\n",
        ),
        (
            "analyze/alias_run.py",
            "import subprocess as sp\ndef f() -> None:\n    sp.run(['ls'])\n",
        ),
        (
            "analyze/shell_int.py",
            "import subprocess\ndef f() -> None:\n"
            "    subprocess.run(['ls'], timeout=1, encoding='utf-8', errors='replace', shell=1)\n",
        ),
        (
            "analyze/alias_os.py",
            "import os as _os\ndef f() -> None:\n    _os.system('ls')\n",
        ),
        (
            "analyze/kw_imp.py",
            "import importlib\ndef f() -> object:\n"
            "    return importlib.import_module(name='clip_atlas.ingest')\n",
        ),
        (
            "analyze/attr_exc.py",
            "import builtins\ndef f() -> None:\n"
            "    try:\n        pass\n    except builtins.Exception:\n        pass\n",
        ),
        (
            "cli.py",
            "import importlib\ndef f() -> object:\n"
            "    return importlib.import_module('clip_atlas.ingest')\n",
        ),
    ]
    for fname, code in py_attacks:
        target = src_root / fname
        target.write_text(code, encoding="utf-8")
        errs = guard.check_py_source_file(target, src_root)
        assert len(errs) > 0, fname


def test_hermes_vps_allowlist_boundaries_and_external_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Nightly strict allowlist blocks unauthorized root/README/red-zone files
    assert guard.is_nightly_allowed("src/clip_atlas/cli.py")
    assert guard.is_nightly_allowed("tests/unit/test_nightly_new.py")
    assert guard.is_nightly_allowed("docs/NIGHTLY_REPORT.md")
    assert not guard.is_nightly_allowed("README.md")
    assert not guard.is_nightly_allowed("evil.py")
    assert not guard.is_nightly_allowed("src/clip_atlas/schema.py")
    assert not guard.is_nightly_allowed("vps/run-nightly.sh")

    # 4. Hermes VPS zero-trust boundary check passes on real repo & catches missing guards
    assert guard.check_hermes_vps_boundaries() == []
    sync_path = ROOT / "scripts" / "guard_checks" / "repo_sync.py"
    assert len(sync_path.read_text(encoding="utf-8").splitlines()) <= 260
    with tempfile.TemporaryDirectory() as fake_dir:
        fake_root = Path(fake_dir)
        (fake_root / "vps").mkdir()
        for name in ("run-nightly.sh", "setup-vps.sh", "register-cron.sh"):
            (fake_root / "vps" / name).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        vps_errs = guard.check_hermes_vps_boundaries(fake_root)
        expected_tokens = [
            "GH_TOKEN",
            "Circuit breaker state",
            "YAML profile generation",
            "PAUSE_NIGHTLY",
            "low-speed",
            "BatchMode",
            "NOTIFIED",
            "S1_COMMITS",
            "Escalation",
            "multi-slot",
        ]
        for token in expected_tokens:
            assert any(token in e for e in vps_errs), f"Missing contract error for {token}"
    bash_bin = shutil.which("bash")
    for sh_name in ("run-nightly.sh", "register-cron.sh", "setup-vps.sh"):
        sh_path = ROOT / "vps" / sh_name
        assert b"\r" not in sh_path.read_bytes(), sh_name
        if bash_bin:
            chk = subprocess.run(
                [bash_bin, "-n", str(sh_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            assert chk.returncode == 0, chk.stderr

    # 5. External CLIP_ATLAS_ATTEMPTS_FILE isolates circuit breaker outside repo
    ext_attempts = tmp_path / "external" / "attempts.json"
    monkeypatch.setenv("CLIP_ATLAS_ATTEMPTS_FILE", str(ext_attempts))
    assert guard.update_circuit_breaker("nightly/test", passed=False) == 1
    assert ext_attempts.is_file()
    assert guard.update_circuit_breaker("nightly/test", passed=True) == 0


def test_ci_nightly_blocks_unauthorized_files_dirty_tree_and_zero_output() -> None:
    exact_map: dict[str, str] = {
        "git rev-parse --abbrev-ref HEAD": "nightly/20261216\n",
        "git -c core.quotePath=false diff --no-renames --no-ext-diff --no-textconv"
        " --text --name-only origin/dev": "README.md\n",
        "git status --porcelain": " M README.md\n",
        "git rev-list --count origin/dev..HEAD": "0\n",
        "git diff --no-renames --no-ext-diff --no-textconv --text origin/dev -- tests/": (
            "+def test_only_one():\n"
        ),
    }

    def fake_run(
        cmd: list[str], timeout: int = 300, *, quiet: bool = False
    ) -> subprocess.CompletedProcess[str]:
        _ = (timeout, quiet)
        out = exact_map.get(" ".join(cmd), "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    with patch("guard_checks.git_ops.run", side_effect=fake_run):
        branch, errs = guard.check_nightly_boundaries(mode="ci-nightly", quiet=True)
    assert branch == "nightly/20261216"
    assert any("Unauthorized zone violation: README.md" in e for e in errs)
    assert any("clean working tree" in e for e in errs)
    assert any("0 commits ahead" in e for e in errs)
    assert any("minimum 2 required" in e for e in errs)

    # Proof verification rejects coverage < min_cov in ci-nightly
    tree_hash = "0123456789abcdef"
    sig = guard.compute_proof_signature(tree_hash, 0, "nightly", "67", "95%")
    low_cov = (
        f"GUARD_PROOF: sha=abc1234 | code_tree={tree_hash} | dirty=0 | "
        f"mode=nightly | utc=2026-12-16T12:00:00Z | tests=67 | branch_cov=95% | sig={sig}"
    )
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "NIGHTLY_REPORT.md"
        p.write_text(low_cov + "\n", encoding="utf-8")
        cov_errs = guard.verify_proof_in_file(p, expected_code_tree=tree_hash, min_cov=100)
        assert any("below required 100%" in e for e in cov_errs)


def test_env_independent_binary_resolution_and_doctor_mocks() -> None:
    """Guarantee 100% branch coverage regardless of host PATH binary availability."""
    with patch("clip_atlas.analyze.keyframes.shutil.which", return_value="/usr/bin/ffmpeg"):
        assert resolve_ffmpeg("ffmpeg") == "/usr/bin/ffmpeg"
    with patch("clip_atlas.ingest.media.shutil.which", return_value="/usr/bin/ffprobe"):
        assert _resolve_binary("ffprobe") == "/usr/bin/ffprobe"
    with (
        patch("clip_atlas.cli.shutil.which", return_value="/usr/bin/silent"),
        patch(
            "clip_atlas.cli.subprocess.run",
            return_value=subprocess.CompletedProcess(["/usr/bin/silent"], 0, "", ""),
        ),
    ):
        assert _probe_tool("silent") == "/usr/bin/silent"
    runner = CliRunner()
    with (
        patch("clip_atlas.cli._probe_tool", return_value="mock-ok"),
        patch("clip_atlas.cli.detect_ffmpeg_fps_mode", return_value=["-fps_mode", "vfr"]),
    ):
        res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0
    assert "-fps_mode vfr" in res.stdout
