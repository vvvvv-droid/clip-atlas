from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

from guard_checks import (
    MAX_CLI_LINES,
    MAX_FUNC_LINES,
    MAX_GUARD_MODULE_LINES,
    MAX_PY_LINES,
    MAX_TEST_FUNC_LINES,
    MAX_TEST_PY_LINES,
    MIN_LAYER_PARTS,
    REPO_ANTI_CHEAT,
    ROOT,
)
from guard_checks.py_imports import (
    check_import_boundaries,
    check_layer_exports,
    collect_module_aliases,
    extract_imported_layers,
)
from guard_checks.py_safety import (
    check_common_node_safety,
    check_func_hygiene,
    check_src_node_safety,
    is_broad_suppress_call,
    is_dummy_assert,
    is_silent_except_handler,
    test_func_has_assertion,
)

__all__ = [
    "check_orphan_python_modules",
    "check_py_source_file",
    "check_python_architecture",
    "check_test_ast_file",
    "extract_imported_layers",
]


def check_py_source_file(py_file: Path, src_root: Path) -> list[str]:
    errors: list[str] = []
    rel = py_file.relative_to(src_root)
    rel_posix = rel.as_posix()
    text = py_file.read_text(encoding="utf-8")
    limit = MAX_CLI_LINES if rel_posix == "cli.py" else MAX_PY_LINES
    line_count = len(text.splitlines())
    if line_count > limit:
        errors.append(f"Python line limit exceeded ({line_count} > {limit}): {rel_posix}")
    for pattern, msg in REPO_ANTI_CHEAT:
        if re.search(pattern, text, re.MULTILINE):
            errors.append(f"Repo anti-cheat violation in {rel_posix}: {msg}")
    tree = ast.parse(text, filename=str(py_file))
    aliases = collect_module_aliases(tree)
    errors.extend(check_func_hygiene(tree, rel_posix, MAX_FUNC_LINES, forbid_inline_imports=True))
    errors.extend(check_layer_exports(tree, rel))
    current_layer = rel.parts[0] if len(rel.parts) > 1 else ""
    for node in ast.walk(tree):
        errors.extend(check_src_node_safety(node, rel_posix, aliases))
        errors.extend(check_import_boundaries(node, rel, rel_posix, current_layer, aliases))
    return errors


def check_test_ast_file(py_file: Path, tests_root: Path) -> list[str]:
    errors: list[str] = []
    rel_posix = f"tests/{py_file.relative_to(tests_root).as_posix()}"
    text = py_file.read_text(encoding="utf-8")
    line_count = len(text.splitlines())
    if line_count > MAX_TEST_PY_LINES:
        errors.append(
            f"Test file line limit exceeded ({line_count} > {MAX_TEST_PY_LINES}): {rel_posix}"
        )
    for pattern, msg in REPO_ANTI_CHEAT:
        if re.search(pattern, text, re.MULTILINE):
            errors.append(f"Repo anti-cheat violation in {rel_posix}: {msg}")
    tree = ast.parse(text, filename=str(py_file))
    aliases = collect_module_aliases(tree)
    errors.extend(check_func_hygiene(tree, rel_posix, MAX_TEST_FUNC_LINES))
    for node in ast.walk(tree):
        errors.extend(check_common_node_safety(node, rel_posix, aliases))
        if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(
            node, require_raise=True
        ):
            errors.append(f"Silent/bare except forbidden in {rel_posix}:{node.lineno}")
        if isinstance(node, ast.Call) and is_broad_suppress_call(node):
            errors.append(f"Broad suppress forbidden in {rel_posix}:{node.lineno}")
        if isinstance(node, ast.Assert) and is_dummy_assert(node):
            errors.append(f"Dummy constant assert forbidden in {rel_posix}:{node.lineno}")
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
            and not test_func_has_assertion(node)
        ):
            errors.append(
                f"Assertion-free test forbidden in {rel_posix}:{node.lineno} ({node.name})"
            )
    return errors


def _collect_internal_imports(root_dir: Path) -> set[str]:
    imported: set[str] = set()
    for py_file in sorted(root_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                for alias in node.names:
                    imported.add(f"{node.module}.{alias.name}")
    return imported


def check_orphan_python_modules(src_root: Path, pkg_prefix: str = "clip_atlas") -> list[str]:
    if not src_root.exists():
        return []
    imported = _collect_internal_imports(src_root)
    errors: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root)
        if len(rel.parts) < MIN_LAYER_PARTS or rel.name == "__init__.py":
            continue
        mod_name = f"{pkg_prefix}." + ".".join(rel.with_suffix("").parts)
        raw_sub = ".".join(rel.with_suffix("").parts)
        if mod_name not in imported and raw_sub not in imported:
            errors.append(f"Orphan Python module forbidden (unused): {rel.as_posix()}")
    return errors


def _check_guard_self(guard_file: Path) -> list[str]:
    text = guard_file.read_text(encoding="utf-8")
    rel_posix = (
        guard_file.relative_to(ROOT).as_posix()
        if guard_file.is_relative_to(ROOT)
        else guard_file.name
    )
    errs: list[str] = []
    line_count = len(text.splitlines())
    if line_count > MAX_GUARD_MODULE_LINES:
        errs.append(
            f"Guard module ceiling exceeded ({line_count} > {MAX_GUARD_MODULE_LINES}): {rel_posix}"
        )
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            for pattern, msg in REPO_ANTI_CHEAT:
                if re.search(pattern, tok.string):
                    errs.append(f"Comment anti-cheat violation in {rel_posix}: {msg}")
    guard_tree = ast.parse(text, filename=str(guard_file))
    aliases = collect_module_aliases(guard_tree)
    errs.extend(check_func_hygiene(guard_tree, rel_posix, MAX_FUNC_LINES))
    for node in ast.walk(guard_tree):
        errs.extend(check_common_node_safety(node, rel_posix, aliases))
    return errs


def check_python_architecture() -> list[str]:
    errors: list[str] = []
    src_root = ROOT / "src" / "clip_atlas"
    if src_root.exists():
        for py_file in sorted(src_root.rglob("*.py")):
            errors.extend(check_py_source_file(py_file, src_root))
        errors.extend(check_orphan_python_modules(src_root))
    tests_root = ROOT / "tests"
    if tests_root.exists():
        for py_file in sorted(tests_root.rglob("*.py")):
            errors.extend(check_test_ast_file(py_file, tests_root))
    scripts_root = ROOT / "scripts"
    if scripts_root.exists():
        for py_file in sorted(scripts_root.rglob("*.py")):
            errors.extend(_check_guard_self(py_file))
        errors.extend(check_orphan_python_modules(scripts_root, pkg_prefix="scripts"))
    return errors
