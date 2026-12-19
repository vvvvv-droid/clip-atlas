from __future__ import annotations

import ast
from pathlib import Path

from guard_checks import (
    CORE_ISOLATED_MODULES,
    FORBIDDEN_CORE_IMPORTS,
    FORBIDDEN_LAYER_UPWARD_IMPORTS,
    LAYERS,
    MIN_LAYER_PARTS,
    MIN_SUBMODULE_PARTS,
    ORCHESTRATORS,
)


def collect_module_aliases(tree: ast.AST) -> dict[str, str]:
    """Map local import aliases (e.g. `import subprocess as sp`) to canonical module names."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                aliases[local] = f"{node.module}.{alias.name}"
    return aliases


def _layer_from_module(name: str, allowed: set[str] | None = None) -> str | None:
    targets = allowed if allowed is not None else LAYERS
    parts = name.split(".")
    if len(parts) >= MIN_LAYER_PARTS and parts[0] == "clip_atlas" and parts[1] in targets:
        return parts[1]
    return None


def _extract_dynamic_import_layers(
    node: ast.Call,
    allowed: set[str] | None = None,
    aliases: dict[str, str] | None = None,
) -> list[str]:
    func = node.func
    alias_map = aliases or {}
    is_import_call = (
        isinstance(func, ast.Name)
        and (func.id == "__import__" or alias_map.get(func.id) == "importlib.import_module")
    ) or (isinstance(func, ast.Attribute) and func.attr in {"import_module", "__import__"})
    if not is_import_call:
        return []
    target_arg = node.args[0] if node.args else None
    if target_arg is None:
        target_arg = next((kw.value for kw in node.keywords if kw.arg == "name"), None)
    if target_arg is None:
        return []
    if isinstance(target_arg, ast.Constant) and isinstance(target_arg.value, str):
        layer = _layer_from_module(target_arg.value, allowed)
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
    aliases: dict[str, str] | None = None,
) -> list[str]:
    targets = allowed if allowed is not None else LAYERS
    if isinstance(node, ast.Call):
        return _extract_dynamic_import_layers(node, targets, aliases)
    if isinstance(node, ast.Import):
        return [layer for a in node.names if (layer := _layer_from_module(a.name, targets))]
    if not isinstance(node, ast.ImportFrom):
        return []
    if node.level == 0:
        if node.module == "clip_atlas":
            return [a.name for a in node.names if a.name in targets]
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
            extra = node.names if node.module == "clip_atlas" else []
            targets = [node.module, *[f"clip_atlas.{a.name}" for a in extra]]
            for target in targets:
                errs.extend(_check_orchestrator_module_target(target, rel_posix, lineno))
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


def check_layer_exports(tree: ast.Module, rel: Path) -> list[str]:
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


def check_import_boundaries(
    node: ast.AST,
    rel: Path,
    rel_posix: str,
    current_layer: str,
    aliases: dict[str, str] | None = None,
) -> list[str]:
    errs: list[str] = []
    lineno = getattr(node, "lineno", 0)
    if rel_posix in CORE_ISOLATED_MODULES:
        for target in extract_imported_layers(node, FORBIDDEN_CORE_IMPORTS, rel, aliases):
            errs.append(
                f"Core isolation violation in {rel_posix}:{lineno}: cannot import '{target}'"
            )
    elif current_layer in LAYERS:
        for target in extract_imported_layers(node, FORBIDDEN_LAYER_UPWARD_IMPORTS, rel, aliases):
            if target != current_layer:
                errs.append(
                    f"Cross-layer import forbidden in {rel_posix}:{lineno}: "
                    f"'{current_layer}' cannot import '{target}' (use schema.py)"
                )
    elif rel.stem in ORCHESTRATORS:
        errs.extend(_check_orchestrator_facade_imports(node, rel_posix))
        if isinstance(node, ast.Call):
            for target in _extract_dynamic_import_layers(
                node, FORBIDDEN_LAYER_UPWARD_IMPORTS, aliases
            ):
                errs.append(
                    f"Dynamic import forbidden in orchestrator {rel_posix}:{lineno}: '{target}'"
                )
    return errs
