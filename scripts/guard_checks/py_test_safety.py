from __future__ import annotations

import ast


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
