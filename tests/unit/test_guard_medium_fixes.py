from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_medium", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()
RUN = "subprocess.run(cmd, timeout={t}, encoding='utf-8', errors='replace'{extra})\n"


def _safety_errors(code: str) -> list[str]:
    from guard_checks.py_safety import check_common_node_safety

    errs: list[str] = []
    for node in ast.walk(ast.parse(code)):
        errs.extend(check_common_node_safety(node, "x.py"))
    return errs


def test_subprocess_kwargs_expansion_blocked() -> None:
    code = "import subprocess\n" + RUN.format(t=5, extra=", **{'shell': True}")
    assert any("**kwargs" in e for e in _safety_errors(code))


def test_subprocess_timeout_none_and_zero_blocked() -> None:
    for t in ("None", "0", "-1"):
        code = "import subprocess\n" + RUN.format(t=t, extra="")
        assert any("missing mandatory timeout" in e for e in _safety_errors(code))


def test_subprocess_valid_call_passes() -> None:
    code = "import subprocess\n" + RUN.format(t=5, extra="")
    assert _safety_errors(code) == []


def test_from_package_root_import_layer_detected() -> None:
    node = ast.parse("from clip_atlas import sources, schema\n").body[0]
    assert guard.extract_imported_layers(node) == ["sources"]


def test_pytest_skip_call_in_anti_cheat() -> None:
    from guard_checks.git_ops import DIFF_ANTI_CHEAT

    line = "+    pytest.skip('later')"
    assert any(re.search(pat, line, re.MULTILINE) for pat, _ in DIFF_ANTI_CHEAT)


def test_startup_customization_files_are_red_zone() -> None:
    assert guard.is_red_zone("src/usercustomize.py")
    assert guard.is_red_zone(".gitmodules")
    assert not guard.is_red_zone("src/clip_atlas/sources/rss.py")
