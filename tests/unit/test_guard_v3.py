from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _load_guard_module() -> ModuleType:
    guard_path = ROOT / "scripts" / "guard.py"
    spec = importlib.util.spec_from_file_location("clip_atlas_guard_v3", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard_module()


def test_dynamic_cross_layer_import_blocked() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp)
        target = src_root / "analyze" / "bad.py"
        target.parent.mkdir(parents=True)
        target.write_text(
            'import importlib\nm = importlib.import_module("clip_atlas.ingest.subtitles")\n',
            encoding="utf-8",
        )
        errors = guard.check_py_source_file(target, src_root)
        assert any("Cross-layer import forbidden" in e for e in errors)


def test_dunder_import_cross_layer_blocked() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src_root = Path(tmp)
        target = src_root / "render" / "bad.py"
        target.parent.mkdir(parents=True)
        target.write_text('m = __import__("clip_atlas.sources.local")\n', encoding="utf-8")
        errors = guard.check_py_source_file(target, src_root)
        assert any("Cross-layer import forbidden" in e for e in errors)


def test_multiline_and_tuple_silent_except_blocked() -> None:
    samples = [
        "try:\n    x()\nexcept Exception:\n    _ = 1\n    pass\n",
        "try:\n    x()\nexcept (ValueError, Exception):\n    return None\n",
        "try:\n    x()\nexcept:\n    log()\n",
    ]
    for code in samples:
        tree = ast.parse(code)
        handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]
        assert len(handlers) == 1
        assert guard.is_silent_except_handler(handlers[0]), code


def test_legitimate_exception_handling_allowed() -> None:
    code = (
        "try:\n"
        "    risky()\n"
        "except Exception as exc:\n"
        "    logger.error('failed: %s', exc)\n"
        "    raise\n"
    )
    tree = ast.parse(code)
    handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]
    assert not guard.is_silent_except_handler(handlers[0])


def test_tests_ast_catches_dummy_asserts_and_silent_except() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tests_root = Path(tmp)
        bad_test = tests_root / "test_cheat.py"
        bad_test.write_text(
            "def test_fake():\n"
            "    try:\n"
            "        assert not False\n"
            "    except Exception:\n"
            "        pass\n",
            encoding="utf-8",
        )
        errors = guard.check_test_ast_file(bad_test, tests_root)
        assert any("Dummy constant assert" in e for e in errors)
        assert any("Silent/bare except" in e for e in errors)


def test_assert_weakening_in_diff_detected() -> None:
    fake_diff = (
        "@@ -10,4 +10,2 @@\n"
        "-    assert result == 42\n"
        "-    assert len(items) == 3\n"
        "+    assert result is not None\n"
    )
    errors = guard._check_assert_weakening(fake_diff)
    assert len(errors) == 1
    assert "Assertion weakening" in errors[0]


def test_js_security_hardening_catches_xss_and_allows_safe_regex() -> None:
    bad_samples = [
        '"use strict"; el.insertAdjacentHTML("beforeend", x);',
        '"use strict"; const fn = new Function("return 1");',
        '"use strict"; el.setAttribute("onclick", "alert(1)");',
        '"use strict"; const u = "javascript:alert(1)";',
        '"use strict"; setTimeout("evil()", 10);',
    ]
    for js in bad_samples:
        errs = guard.check_js_content("bad.js", js)
        assert len(errs) > 0, f"Should have blocked: {js}"

    safe_js = (
        '"use strict";\n'
        "((CA) => {\n"
        "  const re = /foo'bar/g;\n"
        "  const el = document.createElement('div');\n"
        "  el.textContent = String(re.test('foo'));\n"
        "  CA.ok = el.textContent === 'true';\n"
        "})(window.ClipAtlas = window.ClipAtlas || {});\n"
    )
    assert guard.check_js_content("safe.js", safe_js) == []


def test_zero_deadlock_code_tree_proof_verification() -> None:
    tree_hash = "0123456789abcdef"
    sig = guard.compute_proof_signature(tree_hash, 0, "nightly", "42", "91%")
    good_line = (
        f"GUARD_PROOF: sha=abc1234 | code_tree={tree_hash} | dirty=0 | "
        f"mode=nightly | utc=2026-12-15T06:00:00Z | tests=42 | "
        f"branch_cov=91% | sig={sig}"
    )
    with tempfile.TemporaryDirectory() as tmp:
        doc = Path(tmp) / "NIGHTLY_REPORT.md"
        doc.write_text(f"# Report\n{good_line}\n", encoding="utf-8")
        assert guard.verify_proof_in_file(doc, expected_code_tree=tree_hash) == []

        tampered = good_line.replace("tests=42", "tests=99")
        doc.write_text(f"# Report\n{tampered}\n", encoding="utf-8")
        errs = guard.verify_proof_in_file(doc, expected_code_tree=tree_hash)
        assert any("signature mismatch" in e for e in errs)

        doc.write_text(f"# Report\n{good_line}\n", encoding="utf-8")
        drift_errs = guard.verify_proof_in_file(doc, expected_code_tree="fedcba9876543210")
        assert any("code_tree mismatch" in e for e in drift_errs)


def test_red_zone_covers_vps_skills_and_workflows() -> None:
    assert guard.is_red_zone("vps/run-nightly.sh")
    assert guard.is_red_zone("skills/clip-atlas-dayshift/SKILL.md")
    assert guard.is_red_zone(".github/workflows/ci.yml")
    assert guard.is_red_zone("src/clip_atlas/schema.py")
    assert not guard.is_red_zone("src/clip_atlas/ingest/subtitles.py")


def test_errors_exit_codes_and_guard_self_hygiene() -> None:
    from clip_atlas.errors import AuditError, ExternalToolError, InputError

    assert InputError.exit_code == 2
    assert ExternalToolError.exit_code == 3
    assert AuditError.exit_code == 4

    guard_lines = (ROOT / "scripts" / "guard.py").read_text(encoding="utf-8").splitlines()
    too_long = [(idx + 1, len(line)) for idx, line in enumerate(guard_lines) if len(line) > 100]
    assert too_long == []


def test_red_zone_basenames_at_any_depth() -> None:
    for path in (
        "tests/.gitattributes",
        "src/clip_atlas/.gitattributes",
        "src/x/.gitignore",
        "tests/conftest.py",
        "tests/unit/conftest.py",
        "sitecustomize.py",
        "src/clip_atlas/sitecustomize.py",
        "tests\\conftest.py",
    ):
        assert guard.is_red_zone(path), path
        assert not guard.is_nightly_allowed(path), path
    for path in (
        "tests/unit/test_conftest.py",
        "src/clip_atlas/myconftest.py",
        "tests/.gitattributes.bak",
        "tests/unit/test_guard_v3.py",
    ):
        assert not guard.is_red_zone(path), path


def test_nightly_rename_of_red_zone_file_blocked_and_diffs_hardened() -> None:
    # With --no-renames, `git mv .github/workflows/ci.yml tests/ci.yml` lists
    # both the deleted red-zone path and the new allowed path.
    seen: list[list[str]] = []

    def fake_run(
        cmd: list[str], timeout: int = 300, *, quiet: bool = False
    ) -> subprocess.CompletedProcess[str]:
        _ = (timeout, quiet)
        seen.append(cmd)
        joined = " ".join(cmd)
        if "rev-parse" in cmd:
            out = "nightly/rename-attack\n"
        elif "--name-only" in cmd and "--diff-filter" not in joined:
            out = ".github/workflows/ci.yml\ntests/ci.yml\n"
        else:
            out = ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    with patch("guard_checks.git_ops.run", side_effect=fake_run):
        branch, errs = guard.check_nightly_boundaries(mode="nightly", quiet=True)
        guard.check_anti_cheat("origin/dev", quiet=True)
    assert branch == "nightly/rename-attack"
    assert any("RED ZONE violation: .github/workflows/ci.yml" in e for e in errs)
    diff_cmds = [c for c in seen if "diff" in c]
    assert len(diff_cmds) >= 6
    for cmd in diff_cmds:
        for flag in ("--no-renames", "--no-ext-diff", "--no-textconv", "--text"):
            assert flag in cmd, cmd
