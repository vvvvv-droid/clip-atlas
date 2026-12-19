from __future__ import annotations

import ast

FORBIDDEN_SUBPROCESS_ATTRS = {
    "Popen",
    "call",
    "check_call",
    "check_output",
    "getoutput",
    "getstatusoutput",
}
LOG_ATTRS = {"debug", "info", "warning", "error", "exception", "critical"}


def _is_broad_exception_type(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    broad = {"Exception", "BaseException"}
    if isinstance(exc_type, ast.Name):
        return exc_type.id in broad
    if isinstance(exc_type, ast.Attribute):
        return exc_type.attr in broad
    if isinstance(exc_type, ast.Tuple):
        return any(_is_broad_exception_type(elt) for elt in exc_type.elts)
    return False


def _is_error_reporting_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute) and node.func.attr in LOG_ATTRS:
        return True
    return isinstance(node.func, ast.Name) and node.func.id in {"print", "warn"}


def _has_active_error_handling(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Raise) or _is_error_reporting_call(node):
                return True
    return False


def is_silent_except_handler(handler: ast.ExceptHandler, *, require_raise: bool = False) -> bool:
    if handler.type is None:
        return True
    if not _is_broad_exception_type(handler.type):
        return False
    if require_raise:
        return not any(isinstance(n, ast.Raise) for s in handler.body for n in ast.walk(s))
    return not _has_active_error_handling(handler.body)


def is_broad_suppress_call(node: ast.Call) -> bool:
    func = node.func
    is_suppress = (isinstance(func, ast.Name) and func.id == "suppress") or (
        isinstance(func, ast.Attribute) and func.attr == "suppress"
    )
    if not is_suppress:
        return False
    return any(_is_broad_exception_type(arg) for arg in node.args)


def _is_pure_literal_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.List | ast.Tuple | ast.Set):
        return all(_is_pure_literal_expr(e) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            (k is None or _is_pure_literal_expr(k)) and _is_pure_literal_expr(v)
            for k, v in zip(expr.keys, expr.values, strict=False)
        )
    return False


def _is_trivial_len_check(test: ast.Compare) -> bool:
    if len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    is_len = (
        isinstance(test.left, ast.Call)
        and isinstance(test.left.func, ast.Name)
        and test.left.func.id == "len"
    )
    rhs = test.comparators[0]
    is_zero = isinstance(rhs, ast.Constant) and rhs.value == 0
    return is_len and is_zero and isinstance(test.ops[0], ast.GtE)


def _is_dummy_compare(test: ast.Compare) -> bool:
    if _is_trivial_len_check(test):
        return True
    if _is_pure_literal_expr(test.left) and all(_is_pure_literal_expr(c) for c in test.comparators):
        return True
    return len(test.comparators) == 1 and ast.dump(test.left) == ast.dump(test.comparators[0])


def is_dummy_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Constant) and bool(test.value) is True:
        return True
    if (
        isinstance(test, ast.BoolOp)
        and isinstance(test.op, ast.Or)
        and any(isinstance(v, ast.Constant) and bool(v.value) is True for v in test.values)
    ):
        return True
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return isinstance(test.operand, ast.Constant) and bool(test.operand.value) is False
    return isinstance(test, ast.Compare) and _is_dummy_compare(test)


def test_func_has_assertion(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assert):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"raises", "warns", "fail"}
        ):
            return True
    return False


def _check_subprocess_call(
    node: ast.Call, rel_posix: str, lineno: int, aliases: dict[str, str] | None = None
) -> list[str]:
    func = node.func
    alias_map = aliases or {}
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and (func.value.id == "subprocess" or alias_map.get(func.value.id) == "subprocess")
    ):
        return []
    if func.attr in FORBIDDEN_SUBPROCESS_ATTRS:
        return [f"Forbidden subprocess.{func.attr} in {rel_posix}:{lineno} (use subprocess.run)"]
    if func.attr != "run":
        return []
    errs: list[str] = []
    if any(k.arg is None for k in node.keywords):
        errs.append(f"subprocess.run **kwargs expansion forbidden in {rel_posix}:{lineno}")
    kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
    timeout_kw = kw.get("timeout")
    bad_timeout = timeout_kw is None or isinstance(timeout_kw, ast.UnaryOp)
    if isinstance(timeout_kw, ast.Constant):
        bad_timeout = not (isinstance(timeout_kw.value, int | float) and timeout_kw.value > 0)
    if bad_timeout:
        errs.append(f"subprocess.run missing mandatory timeout= (positive) in {rel_posix}:{lineno}")
    enc = kw.get("encoding")
    if not (isinstance(enc, ast.Constant) and enc.value == "utf-8"):
        errs.append(f"subprocess.run missing encoding='utf-8' in {rel_posix}:{lineno}")
    err_mode = kw.get("errors")
    if not (isinstance(err_mode, ast.Constant) and err_mode.value == "replace"):
        errs.append(f"subprocess.run missing errors='replace' in {rel_posix}:{lineno}")
    shell_kw = kw.get("shell")
    if shell_kw is not None and not (
        isinstance(shell_kw, ast.Constant) and shell_kw.value is False
    ):
        errs.append(f"subprocess.run non-False shell= forbidden in {rel_posix}:{lineno}")
    return errs


def _check_forbidden_attr_or_call(
    node: ast.AST, rel_posix: str, lineno: int, aliases: dict[str, str] | None = None
) -> list[str]:
    errs: list[str] = []
    alias_map = aliases or {}
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.attr == "Any":
            errs.append(f"Explicit *.Any forbidden in {rel_posix}:{lineno}")
        is_os = node.value.id == "os" or alias_map.get(node.value.id) == "os"
        if is_os and node.attr in {"system", "popen"}:
            errs.append(f"os.{node.attr} forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec", "compile"}:
            errs.append(f"Dynamic {node.func.id}() forbidden in {rel_posix}:{lineno}")
        errs.extend(_check_subprocess_call(node, rel_posix, lineno, aliases))
    return errs


def check_common_node_safety(
    node: ast.AST, rel_posix: str, aliases: dict[str, str] | None = None
) -> list[str]:
    errs: list[str] = []
    lineno = getattr(node, "lineno", 0)
    if isinstance(node, ast.ImportFrom):
        if node.module in {"typing", "typing_extensions"} and any(
            alias.name == "Any" for alias in node.names
        ):
            errs.append(f"Explicit Any import forbidden in {rel_posix}:{lineno}")
        if node.module == "subprocess":
            for alias in node.names:
                if alias.name in FORBIDDEN_SUBPROCESS_ATTRS or alias.name == "run":
                    errs.append(
                        f"Direct 'from subprocess import {alias.name}' forbidden in "
                        f"{rel_posix}:{lineno} (use 'import subprocess; subprocess.run(...)')"
                    )
        if node.module == "os":
            for alias in node.names:
                if alias.name in {"system", "popen"}:
                    errs.append(
                        f"Direct 'from os import {alias.name}' forbidden in {rel_posix}:{lineno}"
                    )
    errs.extend(_check_forbidden_attr_or_call(node, rel_posix, lineno, aliases))
    return errs


def check_src_node_safety(
    node: ast.AST, rel_posix: str, aliases: dict[str, str] | None = None
) -> list[str]:
    errs = check_common_node_safety(node, rel_posix, aliases)
    lineno = getattr(node, "lineno", 0)
    if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(node):
        errs.append(f"Silent or bare except forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Call) and is_broad_suppress_call(node):
        errs.append(f"Broad contextlib.suppress forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Global | ast.Nonlocal):
        kind = "global" if isinstance(node, ast.Global) else "nonlocal"
        errs.append(f"Mutable '{kind}' statement forbidden in {rel_posix}:{lineno}")
    return errs


def check_func_hygiene(
    tree: ast.AST, rel_posix: str, max_lines: int, *, forbid_inline_imports: bool = False
) -> list[str]:
    errs: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
        span = end_line - node.lineno + 1
        if span > max_lines:
            errs.append(
                f"Function '{node.name}' exceeds {max_lines} lines "
                f"({span}) in {rel_posix}:{node.lineno}"
            )
        if forbid_inline_imports:
            for child in ast.walk(node):
                if isinstance(child, ast.Import | ast.ImportFrom):
                    errs.append(
                        f"Inline import inside function '{node.name}' forbidden in "
                        f"{rel_posix}:{child.lineno}"
                    )
        if node.returns is None:
            errs.append(f"Function '{node.name}' missing return annotation in {rel_posix}")
        all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        for arg in all_args:
            if arg.arg not in {"self", "cls"} and arg.annotation is None:
                errs.append(
                    f"Parameter '{arg.arg}' of '{node.name}' missing type annotation "
                    f"in {rel_posix}:{node.lineno}"
                )
    return errs
