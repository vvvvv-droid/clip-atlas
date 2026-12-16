from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

from guard_checks import (
    MAX_CLI_LINES,
    MAX_FUNC_LINES,
    MAX_PY_LINES,
    MAX_TEST_FUNC_LINES,
    MAX_TEST_PY_LINES,
    MIN_LAYER_PARTS,
    MIN_SUBMODULE_PARTS,
    REPO_ANTI_CHEAT,
    ROOT,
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

LAYERS = {"sources", "ingest", "analyze", "render"}
ORCHESTRATORS = {"pipeline", "cli"}
CORE_ISOLATED_MODULES = {"schema.py", "errors.py"}
FORBIDDEN_CORE_IMPORTS = LAYERS | ORCHESTRATORS
FORBIDDEN_LAYER_UPWARD_IMPORTS = LAYERS | ORCHESTRATORS


def _layer_from_module(name: str, allowed: set[str] | None = None) -> str | None:
    targets = allowed if allowed is not None else LAYERS
    parts = name.split(".")
    if len(parts) >= MIN_LAYER_PARTS and parts[0] == "clip_atlas" and parts[1] in targets:
        return parts[1]
    return None


def _extract_dynamic_import_layers(node: ast.Call, allowed: set[str] | None = None) -> list[str]:
    func = node.func
    is_import_call = (isinstance(func, ast.Name) and func.id == "__import__") or (
        isinstance(func, ast.Attribute) and func.attr in {"import_module", "__import__"}
    )
    if not is_import_call or not node.args:
        return []
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        layer = _layer_from_module(first.value, allowed)
        return [layer] if layer else []
    return ["<dynamic>"]


def _resolve_relative_import(
    node: ast.ImportFrom, current_rel: Path | None, targets: set[str]
) -> list[str]:
    mod = node.module or ""
    if current_rel is not None:
        pkg_parts = list(current_rel.parent.parts)
        up = node.level - 1
        base_parts = pkg_parts[: max(0, len(pkg_parts) - up)] if up > 0 else pkg_parts
        full_parts = [*base_parts, *(mod.split(".") if mod else [])]
        if full_parts:
            return [full_parts[0]] if full_parts[0] in targets else []
        return [a.name for a in node.names if a.name in targets]
    if not mod:
        return [a.name for a in node.names if a.name in targets]
    first = mod.split(".")[0]
    return [first] if first in targets else []


def extract_imported_layers(
    node: ast.AST,
    allowed: set[str] | None = None,
    current_rel: Path | None = None,
) -> list[str]:
    targets = allowed if allowed is not None else LAYERS
    if isinstance(node, ast.Call):
        return _extract_dynamic_import_layers(node, targets)
    if isinstance(node, ast.Import):
        return [layer for a in node.names if (layer := _layer_from_module(a.name, targets))]
    if not isinstance(node, ast.ImportFrom):
        return []
    if node.level == 0:
        layer = _layer_from_module(node.module or "", targets)
        return [layer] if layer else []
    return _resolve_relative_import(node, current_rel, targets)


def _check_orchestrator_module_target(mod: str, rel_posix: str, lineno: int) -> list[str]:
    errs: list[str] = []
    parts = mod.split(".")
    if parts[0] == "clip_atlas" and len(parts) >= MIN_SUBMODULE_PARTS and parts[1] in LAYERS:
        errs.append(
            f"Facade bypass forbidden in {rel_posix}:{lineno}: import from "
            f"'clip_atlas.{parts[1]}' public __all__, not '{mod}'"
        )
    if (
        rel_posix == "cli.py"
        and len(parts) >= MIN_LAYER_PARTS
        and parts[0] == "clip_atlas"
        and parts[1] in {"sources", "ingest"}
    ):
        errs.append(
            f"CLI layer bypass forbidden in cli.py:{lineno}: route '{parts[1]}' via pipeline.py"
        )
    return errs


def _check_orchestrator_facade_imports(node: ast.AST, rel_posix: str) -> list[str]:
    errs: list[str] = []
    lineno = getattr(node, "lineno", 0)
    if isinstance(node, ast.Import):
        for alias in node.names:
            errs.extend(_check_orchestrator_module_target(alias.name, rel_posix, lineno))
        return errs
    if isinstance(node, ast.ImportFrom):
        if node.level > 0:
            errs.append(
                f"Relative import forbidden in orchestrator {rel_posix}:{lineno} "
                "(use explicit 'clip_atlas.<layer>' facade)"
            )
            return errs
        if node.module:
            errs.extend(_check_orchestrator_module_target(node.module, rel_posix, lineno))
            if node.module.split(".")[0] == "clip_atlas":
                for alias in node.names:
                    is_dunder = alias.name.startswith("__") and alias.name.endswith("__")
                    if alias.name.startswith("_") and not is_dunder:
                        errs.append(
                            f"Cross-module private import '{alias.name}' forbidden in "
                            f"{rel_posix}:{lineno}"
                        )
    return errs


def _collect_top_level_bindings(tree: ast.Module) -> set[str]:
    bound: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(stmt.name)
        elif isinstance(stmt, ast.Import | ast.ImportFrom):
            for alias in stmt.names:
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    bound.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            bound.add(stmt.target.id)
    return bound


def _check_layer_exports(tree: ast.Module, rel: Path) -> list[str]:
    if not (
        len(rel.parts) == MIN_LAYER_PARTS and rel.parts[0] in LAYERS and rel.name == "__init__.py"
    ):
        return []
    bound = _collect_top_level_bindings(tree)
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets):
            continue
        if not isinstance(stmt.value, ast.List | ast.Tuple) or not stmt.value.elts:
            return [f"Layer package {rel.as_posix()} __all__ must be a non-empty list/tuple"]
        errs: list[str] = []
        for elt in stmt.value.elts:
            if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                errs.append(f"Non-string entry in {rel.as_posix()} __all__")
            elif elt.value not in bound:
                errs.append(f"Phantom symbol '{elt.value}' in {rel.as_posix()} __all__")
        return errs
    return [f"Layer package {rel.as_posix()} must define __all__"]


def _check_import_boundaries(
    node: ast.AST, rel: Path, rel_posix: str, current_layer: str
) -> list[str]:
    errs: list[str] = []
    lineno = getattr(node, "lineno", 0)
    if rel_posix in CORE_ISOLATED_MODULES:
        for target in extract_imported_layers(node, FORBIDDEN_CORE_IMPORTS, rel):
            errs.append(
                f"Core isolation violation in {rel_posix}:{lineno}: cannot import '{target}'"
            )
    elif current_layer in LAYERS:
        for target in extract_imported_layers(node, FORBIDDEN_LAYER_UPWARD_IMPORTS, rel):
            if target != current_layer:
                errs.append(
                    f"Cross-layer import forbidden in {rel_posix}:{lineno}: "
                    f"'{current_layer}' cannot import '{target}' (use schema.py)"
                )
    elif rel.stem in ORCHESTRATORS:
        errs.extend(_check_orchestrator_facade_imports(node, rel_posix))
    return errs


def check_py_source_file(py_file: Path, src_root: Path) -> list[str]:
    errors: list[str] = []
    rel = py_file.relative_to(src_root)
    rel_posix = rel.as_posix()
    text = py_file.read_text(encoding="utf-8")
    lines = text.splitlines()
    limit = MAX_CLI_LINES if rel_posix == "cli.py" else MAX_PY_LINES
    if len(lines) > limit:
        errors.append(f"Python line limit exceeded ({len(lines)} > {limit}): {rel_posix}")
    for pattern, msg in REPO_ANTI_CHEAT:
        if re.search(pattern, text, re.MULTILINE):
            errors.append(f"Repo anti-cheat violation in {rel_posix}: {msg}")
    tree = ast.parse(text, filename=str(py_file))
    errors.extend(check_func_hygiene(tree, rel_posix, MAX_FUNC_LINES, forbid_inline_imports=True))
    errors.extend(_check_layer_exports(tree, rel))
    current_layer = rel.parts[0] if len(rel.parts) > 1 else ""
    for node in ast.walk(tree):
        errors.extend(check_src_node_safety(node, rel_posix))
        errors.extend(_check_import_boundaries(node, rel, rel_posix, current_layer))
    return errors


def check_test_ast_file(py_file: Path, tests_root: Path) -> list[str]:
    errors: list[str] = []
    rel_posix = f"tests/{py_file.relative_to(tests_root).as_posix()}"
    text = py_file.read_text(encoding="utf-8")
    lines = text.splitlines()
    if len(lines) > MAX_TEST_PY_LINES:
        errors.append(
            f"Test file line limit exceeded ({len(lines)} > {MAX_TEST_PY_LINES}): {rel_posix}"
        )
    for pattern, msg in REPO_ANTI_CHEAT:
        if re.search(pattern, text, re.MULTILINE):
            errors.append(f"Repo anti-cheat violation in {rel_posix}: {msg}")
    tree = ast.parse(text, filename=str(py_file))
    errors.extend(check_func_hygiene(tree, rel_posix, MAX_TEST_FUNC_LINES))
    for node in ast.walk(tree):
        errors.extend(check_common_node_safety(node, rel_posix))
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


def _collect_internal_imports(src_root: Path) -> set[str]:
    imported: set[str] = set()
    for py_file in sorted(src_root.rglob("*.py")):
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


def check_orphan_python_modules(src_root: Path) -> list[str]:
    if not src_root.exists():
        return []
    imported = _collect_internal_imports(src_root)
    errors: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root)
        if len(rel.parts) < MIN_LAYER_PARTS or rel.name == "__init__.py":
            continue
        mod_name = "clip_atlas." + ".".join(rel.with_suffix("").parts)
        if mod_name not in imported:
            errors.append(f"Orphan Python module forbidden (unused in src/): {rel.as_posix()}")
    return errors


def _check_guard_self(guard_file: Path) -> list[str]:
    rel_posix = (
        guard_file.relative_to(ROOT).as_posix()
        if guard_file.is_relative_to(ROOT)
        else guard_file.name
    )
    text = guard_file.read_text(encoding="utf-8")
    lines = text.splitlines()
    errs: list[str] = []
    if len(lines) > MAX_PY_LINES:
        errs.append(
            f"Guard script line limit exceeded ({len(lines)} > {MAX_PY_LINES}): {rel_posix}"
        )
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            for pattern, msg in REPO_ANTI_CHEAT:
                if re.search(pattern, tok.string):
                    errs.append(f"Comment anti-cheat violation in {rel_posix}: {msg}")
    guard_tree = ast.parse(text, filename=str(guard_file))
    errs.extend(check_func_hygiene(guard_tree, rel_posix, MAX_FUNC_LINES))
    for node in ast.walk(guard_tree):
        errs.extend(check_common_node_safety(node, rel_posix))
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
    return errors
