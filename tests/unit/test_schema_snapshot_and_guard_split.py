from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path
from types import ModuleType

from clip_atlas.schema import AtlasDocument

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_PATH = ROOT / "tests" / "fixtures" / "atlas_schema.snapshot.json"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_split", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def test_atlas_schema_snapshot_contract_guard() -> None:
    """Guard against unauthorized AtlasDocument data contract drift."""
    assert SNAPSHOT_PATH.is_file()
    raw_bytes = SNAPSHOT_PATH.read_bytes()
    assert b"\r" not in raw_bytes

    snapshot_text = raw_bytes.decode("utf-8")
    expected_schema = json.loads(snapshot_text)
    actual_schema = AtlasDocument.model_json_schema()

    assert actual_schema == expected_schema
    canonical_actual = json.dumps(actual_schema, indent=2, sort_keys=True)
    assert canonical_actual == snapshot_text.rstrip("\n")
    assert set(actual_schema["$defs"].keys()) == {
        "Chapter",
        "Cue",
        "Keyframe",
        "MediaFingerprint",
        "SourceKind",
    }
    assert actual_schema["properties"]["schema_version"]["default"] == "1.1"


def test_guard_modular_split_red_zone_code_tree_and_line_limits() -> None:
    """Verify modular guard package layout, red-zone coverage, and <=350-line cap."""
    expected_modules = {
        "__init__.py",
        "py_arch.py",
        "py_safety.py",
        "frontend.py",
        "git_ops.py",
        "proof.py",
    }
    checks_dir = ROOT / "scripts" / "guard_checks"
    actual_modules = {p.name for p in checks_dir.glob("*.py")}
    assert expected_modules.issubset(actual_modules)

    for py_file in sorted((ROOT / "scripts").rglob("*.py")):
        lines = py_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) <= guard.MAX_PY_LINES, f"{py_file} has {len(lines)} lines"
        assert all(len(line) <= 100 for line in lines), f"{py_file} has line > 100 chars"

    assert "scripts" in guard.CODE_TREE_TARGETS
    assert "scripts/guard.py" not in guard.CODE_TREE_TARGETS
    assert "scripts/" in guard.RED_ZONE_PREFIXES
    assert guard.is_red_zone("scripts/guard.py")
    assert guard.is_red_zone("scripts/guard_checks/py_arch.py")
    assert guard.is_red_zone("scripts/guard_checks/proof.py")

    with tempfile.TemporaryDirectory() as tmp:
        oversized = Path(tmp) / "too_big.py"
        oversized.write_text("# line\n" * (guard.MAX_PY_LINES + 1), encoding="utf-8")
        errs = guard._check_guard_self(oversized)
        assert any("Guard script line limit exceeded" in e for e in errs)
