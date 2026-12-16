from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ATTEMPTS_FILE = ROOT / ".nightly_attempts.json"

RED_ZONE_FILES = {
    "AGENTS.md",
    "pyproject.toml",
    ".gitattributes",
    ".editorconfig",
    ".gitignore",
    "scripts/guard.py",
    "scripts/pre-push.sh",
    "docs/SPEC.md",
    "docs/TASKS.md",
    "docs/HANDOFF.md",
    "docs/GUARD_AND_SETUP.md",
    "src/clip_atlas/schema.py",
    "src/clip_atlas/errors.py",
    "src/clip_atlas/render/templates/style.css",
}
RED_ZONE_PREFIXES = (".github/workflows/", "vps/", "skills/")
LAYERS = {"sources", "ingest", "analyze", "render"}
ORCHESTRATORS = {"pipeline", "cli"}
CORE_ISOLATED_MODULES = {"schema.py", "errors.py"}
FORBIDDEN_CORE_IMPORTS = LAYERS | ORCHESTRATORS
FORBIDDEN_LAYER_UPWARD_IMPORTS = LAYERS | ORCHESTRATORS
CODE_TREE_TARGETS = ("src", "tests", "pyproject.toml", "scripts/guard.py")

MAX_PY_LINES = 350
MAX_TEST_PY_LINES = 400
MAX_CLI_LINES = 120
MAX_FUNC_LINES = 60
MAX_TEST_FUNC_LINES = 85
MAX_HTML_LINES = 150
MAX_CSS_LINES = 350
MAX_JS_LINES = 250
MAX_JS_FUNC_LINES = 60
MAX_NIGHTLY_YELLOW_CHANGED_LINES = 150
MAX_NIGHTLY_ATTEMPTS = 3
EXIT_CIRCUIT_BREAKER = 5
MIN_LAYER_PARTS = 2
MIN_SUBMODULE_PARTS = 3
MIN_NUMSTAT_PARTS = 2

FORBIDDEN_SUBPROCESS_ATTRS = {
    "Popen",
    "call",
    "check_call",
    "check_output",
    "getoutput",
    "getstatusoutput",
}

DIFF_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"^\+.*#\s*type:\s*ignore\b", "# type: ignore added"),
    (r"^\+.*#\s*(ruff:\s*)?noqa\b", "# noqa added"),
    (r"^\+.*#\s*fmt:\s*off\b", "# fmt: off added"),
    (r"^\+.*#\s*pragma:\s*no\s*cover\b", "# pragma: no cover added"),
    (r"^\+.*(pytest\.mark\.(skip|skipif|xfail)|@unittest\.skip)", "Skipped/xfail test added"),
    (r"^\+\s*assert\s+(True|1)\s*$", "Dummy assert True/1 added"),
    (r"^-\s*def\s+test_", "Existing test function deleted or renamed"),
]

REPO_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"#\s*type:\s*ignore\b", "# type: ignore forbidden"),
    (r"#\s*(ruff:\s*)?noqa\b", "# noqa forbidden"),
    (r"#\s*fmt:\s*off\b", "# fmt: off forbidden"),
    (r"#\s*pragma:\s*no\s*cover\b", "# pragma: no cover forbidden"),
    (r"(pytest\.mark\.(skip|skipif|xfail)|@unittest\.skip)", "Skipped/xfail test forbidden"),
]

FORBIDDEN_JS_PATTERNS: list[tuple[str, str]] = [
    (r"\bcrypto\.subtle\b", "crypto.subtle is unavailable under file://"),
    (r"\.(innerHTML|outerHTML|srcdoc)\s*=", "Direct innerHTML/outerHTML/srcdoc (XSS risk)"),
    (r"\.insertAdjacentHTML\s*\(", "insertAdjacentHTML is forbidden (XSS risk)"),
    (r"\.createContextualFragment\s*\(", "createContextualFragment is forbidden (XSS risk)"),
    (r"\b(eval|Function|document\.write|document\.writeln)\s*\(", "Forbidden dynamic JS execution"),
    (r"\bnew\s+(Function|DOMParser)\s*\(", "Forbidden dynamic Function/DOMParser constructor"),
    (r"\bset(?:Timeout|Interval)\s*\(\s*\"\"", "String-based setTimeout/setInterval is forbidden"),
    (
        r"\.on(?:click|dblclick|mousedown|mouseup|mouseover|mouseout|keydown|keyup|keypress|"
        r"change|input|submit|focus|blur|load|error|scroll|wheel|contextmenu|drag\w*|touch\w*)\s*=",
        "Direct DOM .on* event property assignment forbidden (use addEventListener)",
    ),
    (r"\bvar\s+", "Use const/let instead of var"),
    (r"(?<![=!])==(?!=)|(?<![=!])!=(?!=)", "Use strict === / !== instead of == / !="),
    (r"\bconsole\.(?:log|debug|info|warn)\s*\(", "Remove console debugging statements"),
]

FORBIDDEN_RAW_JS_PATTERNS: list[tuple[str, str]] = [
    (r"""\.setAttribute\s*\(\s*['"`]on[a-z]+['"`]""", "Inline event handler setAttribute('on...')"),
    (r"""['"`]\s*(?:javascript|vbscript)\s*:""", "javascript:/vbscript: URI literal is forbidden"),
    (r"""['"`]\s*data\s*:\s*text/html""", "data:text/html URI literal is forbidden (XSS risk)"),
]

FORBIDDEN_HTML_PATTERNS: list[tuple[str, str]] = [
    (r"\bon[a-z]+\s*=", "Inline HTML event handler attribute forbidden"),
    (r"""(?:href|src|action|data)\s*=\s*['"]?\s*(?:javascript|vbscript)\s*:""", "JS URI forbidden"),
    (r"""(?:href|src|action|poster)\s*=\s*['"]?\s*(?:https?:)?//""", "External URL forbidden"),
]

FORBIDDEN_CSS_PATTERNS: list[tuple[str, str]] = [
    (r"@import\b", "@import forbidden in offline style.css"),
    (r"url\(\s*['\"]?(?:https?:)?//", "External URL forbidden in offline style.css"),
]

PROOF_REGEX = re.compile(
    r"GUARD_PROOF:\s*sha=(?P<sha>[0-9a-f]+|uncommitted)\s*\|\s*"
    r"code_tree=(?P<code_tree>[0-9a-f]{16})\s*\|\s*"
    r"dirty=(?P<dirty>[01])\s*\|\s*"
    r"mode=(?P<mode>[a-z-]+)\s*\|\s*"
    r"utc=(?P<utc>\S+)\s*\|\s*"
    r"tests=(?P<tests>\S+)\s*\|\s*"
    r"branch_cov=(?P<cov>\S+)\s*\|\s*"
    r"sig=(?P<sig>[0-9a-f]{16})"
)

GET_BY_ID_RE = re.compile(r"""document\.getElementById\(\s*["']([A-Za-z0-9_-]+)["']\s*\)""")
HTML_ID_RE = re.compile(r"""\bid\s*=\s*["']([A-Za-z0-9_-]+)["']""")
JS_FUNC_RE = re.compile(r"\b(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\([^)]*\)\s*\{")
JS_ARROW_FUNC_RE = re.compile(
    r"\b(?:const|let)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z0-9_$]+)\s*=>\s*\{"
)
REGEX_PREV_CHARS = set("=(:,![&|?{};")
REGEX_PREV_KEYWORDS = {"return", "typeof", "void", "delete", "throw", "case", "in", "of"}
CA_EXPORT_RE = re.compile(r"\bCA\.([A-Za-z0-9_$]+)\s*=\s*\{([^}]*)\}", re.DOTALL)
CA_REF_RE = re.compile(r"\bCA\.([A-Za-z0-9_$]+)\.([A-Za-z0-9_$]+)\b")


def run(
    cmd: list[str], timeout: int = 300, *, quiet: bool = False
) -> subprocess.CompletedProcess[str]:
    if not quiet:
        print(f"$ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def is_red_zone(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return norm in RED_ZONE_FILES or norm.startswith(RED_ZONE_PREFIXES)


def _is_regex_start(text: str, idx: int) -> bool:
    j = idx - 1
    while j >= 0 and text[j] in " \t\r\n":
        j -= 1
    if j < 0 or text[j] in REGEX_PREV_CHARS:
        return True
    if text[j].isalpha() or text[j] == "_":
        k = j
        while k >= 0 and (text[k].isalnum() or text[k] in "_$"):
            k -= 1
        return text[k + 1 : j + 1] in REGEX_PREV_KEYWORDS
    return False


def _consume_quoted(text: str, start: int, quote: str) -> tuple[str, int]:
    n = len(text)
    i = start + 1
    newlines = 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            newlines += 1
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                newlines += 1
            i += 2
            continue
        if ch == quote:
            return '""' + ("\n" * newlines), i + 1
        i += 1
    return '""' + ("\n" * newlines), n


def _consume_template_expr(text: str, start: int) -> tuple[str, int]:
    n = len(text)
    i = start
    parts: list[str] = [" ("]
    depth = 1
    while i < n and depth > 0:
        c = text[i]
        if c in {"'", '"', "`"}:
            sub, i = _consume_quoted(text, i, c)
            parts.append(sub)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                i += 1
                break
        parts.append(c)
        i += 1
    parts.append(") ")
    return "".join(parts), i


def _consume_template_literal(text: str, start: int) -> tuple[str, int]:
    """Strip template text while preserving ${...} expression code for security scanning."""
    n = len(text)
    i = start + 1
    parts: list[str] = ['""']
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                parts.append("\n")
            i += 2
            continue
        if ch == "`":
            return "".join(parts), i + 1
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            expr_txt, i = _consume_template_expr(text, i + 2)
            parts.append(expr_txt)
            continue
        if ch == "\n":
            parts.append("\n")
        i += 1
    return "".join(parts), n


def _consume_regex_literal(text: str, start: int) -> int:
    n = len(text)
    i = start + 1
    in_class = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and text[i].isalpha():
                i += 1
            return i
        elif ch == "\n":
            return start + 1
        i += 1
    return n


def strip_js_comments_and_strings(text: str) -> str:
    """Deterministic JS lexer preserving line numbers without misparsing division '/'."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        two = text[i : i + 2]
        ch = text[i]
        if two == "//":
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif two == "/*":
            end = text.find("*/", i + 2)
            chunk = text[i:] if end == -1 else text[i : end + 2]
            out.append("\n" * chunk.count("\n"))
            i = n if end == -1 else end + 2
        elif ch in {"'", '"'}:
            repl, i = _consume_quoted(text, i, ch)
            out.append(repl)
        elif ch == "`":
            repl, i = _consume_template_literal(text, i)
            out.append(repl)
        elif ch == "/" and _is_regex_start(text, i):
            out.append('""')
            i = _consume_regex_literal(text, i)
        else:
            out.append(ch)
            i += 1
    return "".join(out)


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


def _is_broad_exception_type(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    broad = {"Exception", "BaseException"}
    if isinstance(exc_type, ast.Name):
        return exc_type.id in broad
    if isinstance(exc_type, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id in broad for elt in exc_type.elts)
    return False


LOG_ATTRS = {"debug", "info", "warning", "error", "exception", "critical"}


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


def _is_broad_suppress_call(node: ast.Call) -> bool:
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


def _is_dummy_assert(node: ast.Assert) -> bool:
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


def _test_func_has_assertion(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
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


def _check_subprocess_call(node: ast.Call, rel_posix: str, lineno: int) -> list[str]:
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "subprocess"
    ):
        return []
    if func.attr in FORBIDDEN_SUBPROCESS_ATTRS:
        return [f"Forbidden subprocess.{func.attr} in {rel_posix}:{lineno} (use subprocess.run)"]
    if func.attr != "run":
        return []
    errs: list[str] = []
    kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
    if "timeout" not in kw:
        errs.append(f"subprocess.run missing mandatory timeout= in {rel_posix}:{lineno}")
    enc = kw.get("encoding")
    if not (isinstance(enc, ast.Constant) and enc.value == "utf-8"):
        errs.append(f"subprocess.run missing encoding='utf-8' in {rel_posix}:{lineno}")
    err_mode = kw.get("errors")
    if not (isinstance(err_mode, ast.Constant) and err_mode.value == "replace"):
        errs.append(f"subprocess.run missing errors='replace' in {rel_posix}:{lineno}")
    shell_kw = kw.get("shell")
    if isinstance(shell_kw, ast.Constant) and shell_kw.value is True:
        errs.append(f"subprocess.run shell=True forbidden in {rel_posix}:{lineno}")
    return errs


def _check_forbidden_attr_or_call(node: ast.AST, rel_posix: str, lineno: int) -> list[str]:
    errs: list[str] = []
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.attr == "Any":
            errs.append(f"Explicit *.Any forbidden in {rel_posix}:{lineno}")
        if node.value.id == "os" and node.attr in {"system", "popen"}:
            errs.append(f"os.{node.attr} forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec", "compile"}:
            errs.append(f"Dynamic {node.func.id}() forbidden in {rel_posix}:{lineno}")
        errs.extend(_check_subprocess_call(node, rel_posix, lineno))
    return errs


def _check_common_node_safety(node: ast.AST, rel_posix: str) -> list[str]:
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
    errs.extend(_check_forbidden_attr_or_call(node, rel_posix, lineno))
    return errs


def _check_src_node_safety(node: ast.AST, rel_posix: str) -> list[str]:
    errs = _check_common_node_safety(node, rel_posix)
    lineno = getattr(node, "lineno", 0)
    if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(node):
        errs.append(f"Silent or bare except forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Call) and _is_broad_suppress_call(node):
        errs.append(f"Broad contextlib.suppress forbidden in {rel_posix}:{lineno}")
    if isinstance(node, ast.Global | ast.Nonlocal):
        kind = "global" if isinstance(node, ast.Global) else "nonlocal"
        errs.append(f"Mutable '{kind}' statement forbidden in {rel_posix}:{lineno}")
    return errs


def _check_func_hygiene(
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
    errors.extend(_check_func_hygiene(tree, rel_posix, MAX_FUNC_LINES, forbid_inline_imports=True))
    errors.extend(_check_layer_exports(tree, rel))
    current_layer = rel.parts[0] if len(rel.parts) > 1 else ""
    for node in ast.walk(tree):
        errors.extend(_check_src_node_safety(node, rel_posix))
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
    errors.extend(_check_func_hygiene(tree, rel_posix, MAX_TEST_FUNC_LINES))
    for node in ast.walk(tree):
        errors.extend(_check_common_node_safety(node, rel_posix))
        if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(
            node, require_raise=True
        ):
            errors.append(f"Silent/bare except forbidden in {rel_posix}:{node.lineno}")
        if isinstance(node, ast.Call) and _is_broad_suppress_call(node):
            errors.append(f"Broad suppress forbidden in {rel_posix}:{node.lineno}")
        if isinstance(node, ast.Assert) and _is_dummy_assert(node):
            errors.append(f"Dummy constant assert forbidden in {rel_posix}:{node.lineno}")
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
            and not _test_func_has_assertion(node)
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


def _check_guard_self(guard_self: Path) -> list[str]:
    text = guard_self.read_text(encoding="utf-8")
    errs: list[str] = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            for pattern, msg in REPO_ANTI_CHEAT:
                if re.search(pattern, tok.string):
                    errs.append(f"Comment anti-cheat violation in scripts/guard.py: {msg}")
    guard_tree = ast.parse(text, filename=str(guard_self))
    errs.extend(_check_func_hygiene(guard_tree, "scripts/guard.py", MAX_FUNC_LINES))
    for node in ast.walk(guard_tree):
        errs.extend(_check_common_node_safety(node, "scripts/guard.py"))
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
    guard_self = ROOT / "scripts" / "guard.py"
    if guard_self.is_file():
        errors.extend(_check_guard_self(guard_self))
    return errors


def _check_js_func_lengths(name: str, sanitized: str) -> list[str]:
    errs: list[str] = []
    matches = [*JS_FUNC_RE.finditer(sanitized), *JS_ARROW_FUNC_RE.finditer(sanitized)]
    for match in matches:
        fn_name = match.group(1)
        start_idx = match.end() - 1
        start_line = sanitized.count("\n", 0, match.start()) + 1
        depth = 0
        end_idx = start_idx
        for idx in range(start_idx, len(sanitized)):
            if sanitized[idx] == "{":
                depth += 1
            elif sanitized[idx] == "}":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        end_line = sanitized.count("\n", 0, end_idx) + 1
        span = end_line - start_line + 1
        if span > MAX_JS_FUNC_LINES:
            errs.append(
                f"JS function '{fn_name}' exceeds {MAX_JS_FUNC_LINES} lines ({span}) in {name}"
            )
    return errs


def check_js_content(
    name: str, content: str, *, require_isomorphic_iife: bool = False
) -> list[str]:
    errors: list[str] = []
    lines = content.splitlines()
    if len(lines) > MAX_JS_LINES:
        errors.append(f"JS line limit exceeded ({len(lines)} > {MAX_JS_LINES}): {name}")
    if not content.lstrip().startswith('"use strict";'):
        errors.append(f"JS must start with '\"use strict\";': {name}")
    if require_isomorphic_iife and (
        "window.ClipAtlas" not in content or "globalThis.ClipAtlas" not in content
    ):
        errors.append(
            f"JS module {name} must use isomorphic Browser+Node IIFE "
            "(both window.ClipAtlas and globalThis.ClipAtlas)"
        )
    for pattern, msg in FORBIDDEN_RAW_JS_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            errors.append(f"JS security violation in {name}: {msg}")
    sanitized = strip_js_comments_and_strings(content)
    for pattern, msg in FORBIDDEN_JS_PATTERNS:
        if re.search(pattern, sanitized):
            errors.append(f"JS policy violation in {name}: {msg}")
    errors.extend(_check_js_func_lengths(name, sanitized))
    return errors


def _batch_verify_js_syntax(js_files: list[Path], *, quiet: bool = False) -> list[str]:
    if not js_files:
        return []
    paths_json = json.dumps([p.as_posix() for p in js_files])
    script = (
        "const fs = require('fs'), vm = require('vm');"
        f"for (const p of {paths_json}) {{"
        "  const code = fs.readFileSync(p, 'utf8');"
        "  new vm.Script(code, { filename: p });"
        "}"
    )
    res = run(["node", "-e", script], timeout=30, quiet=quiet)
    if res.returncode != 0:
        return [f"JS syntax verification failed:\n{res.stderr.strip()}"]
    return []


def _check_html_and_css(tpl_dir: Path) -> tuple[set[str], str, list[str]]:
    errors: list[str] = []
    html_text = ""
    html_ids: set[str] = set()
    base_html = tpl_dir / "base.html"
    if base_html.exists():
        html_text = base_html.read_text(encoding="utf-8")
        html_ids = set(HTML_ID_RE.findall(html_text))
        if len(html_text.splitlines()) > MAX_HTML_LINES:
            errors.append(f"base.html line limit exceeded (> {MAX_HTML_LINES})")
        for pattern, msg in FORBIDDEN_HTML_PATTERNS:
            if re.search(pattern, html_text, re.IGNORECASE):
                errors.append(f"HTML security violation in base.html: {msg}")
        script_re = r"<script(?![^>]*type=[\"']application/json[\"'])[^>]*>(.*?)</script>"
        for match in re.finditer(script_re, html_text, re.DOTALL):
            body = re.sub(
                r"\{%.*?%\}|\{\{\s*[A-Za-z0-9_.\s|]+\}\}",
                "",
                match.group(1),
                flags=re.DOTALL,
            ).strip()
            if body:
                errors.append("base.html contains inline JS logic; move all logic to js/*.js")
    errors.extend(_check_style_css(tpl_dir / "style.css"))
    return html_ids, html_text, errors


def _check_style_css(style_css: Path) -> list[str]:
    if not style_css.exists():
        return []
    errs: list[str] = []
    css_text = style_css.read_text(encoding="utf-8")
    css_lines = len(css_text.splitlines())
    if css_lines > MAX_CSS_LINES:
        errs.append(f"style.css line limit exceeded ({css_lines} > {MAX_CSS_LINES})")
    for pattern, msg in FORBIDDEN_CSS_PATTERNS:
        if re.search(pattern, css_text, re.IGNORECASE):
            errs.append(f"CSS offline violation in style.css: {msg}")
    return errs


def check_js_module_contracts(js_sources: dict[str, str]) -> list[str]:
    """Verify every CA.<module>.<member> call resolves to an exported member."""
    exports: dict[str, set[str]] = {}
    sanitized_map: dict[str, str] = {}
    for name, content in js_sources.items():
        sanitized = strip_js_comments_and_strings(content)
        sanitized_map[name] = sanitized
        for match in CA_EXPORT_RE.finditer(sanitized):
            mod, body = match.group(1), match.group(2)
            members = {
                tok.split(":")[0].strip()
                for tok in body.split(",")
                if tok.strip() and tok.split(":")[0].strip().isidentifier()
            }
            exports.setdefault(mod, set()).update(members)
    errors: list[str] = []
    for name, sanitized in sanitized_map.items():
        for match in CA_REF_RE.finditer(sanitized):
            mod, prop = match.group(1), match.group(2)
            if mod not in exports:
                errors.append(f"JS contract violation in {name}: unknown module 'CA.{mod}'")
            elif prop not in exports[mod]:
                errors.append(f"JS contract violation in {name}: 'CA.{mod}.{prop}' is not exported")
    return errors


def check_frontend_templates(*, quiet: bool = False) -> list[str]:
    tpl_dir = ROOT / "src" / "clip_atlas" / "render" / "templates"
    html_ids, html_text, errors = _check_html_and_css(tpl_dir)
    js_dir = tpl_dir / "js"
    if not js_dir.exists():
        return errors
    if not shutil.which("node"):
        return ["Node.js is required for JS syntax verification but was not found on PATH"]
    builder_py = ROOT / "src" / "clip_atlas" / "render" / "builder.py"
    builder_text = builder_py.read_text(encoding="utf-8") if builder_py.exists() else ""
    js_files = sorted(js_dir.glob("*.js"))
    errors.extend(_batch_verify_js_syntax(js_files, quiet=quiet))
    for js_file in js_files:
        content = js_file.read_text(encoding="utf-8")
        errors.extend(check_js_content(js_file.name, content, require_isomorphic_iife=True))
        if html_ids:
            for dom_id in sorted(set(GET_BY_ID_RE.findall(content))):
                if dom_id not in html_ids:
                    errors.append(
                        f"DOM ID mismatch in {js_file.name}: '#{dom_id}' not found in base.html"
                    )
        if builder_text and js_file.name not in builder_text:
            errors.append(f"Orphan JS module not loaded by builder.py: {js_file.name}")
        tpl_var = f"js_{js_file.stem}"
        if html_text and tpl_var not in html_text:
            errors.append(f"Orphan JS module not injected in base.html: {{{{ {tpl_var} }}}}")
    js_sources = {p.name: p.read_text(encoding="utf-8") for p in js_files}
    errors.extend(check_js_module_contracts(js_sources))
    return errors


def check_shell_scripts(*, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    sh_files = [
        *sorted((ROOT / "vps").glob("*.sh")),
        *sorted((ROOT / "scripts").glob("*.sh")),
    ]
    bash_bin = shutil.which("bash")
    for sh_file in sh_files:
        rel_posix = sh_file.relative_to(ROOT).as_posix()
        raw = sh_file.read_bytes()
        if b"\r" in raw:
            errors.append(
                f"CRLF line endings forbidden in shell script (breaks Linux VPS): {rel_posix}"
            )
        text = raw.decode("utf-8", errors="replace")
        if not text.startswith("#!/usr/bin/env "):
            errors.append(f"Shell script missing '#!/usr/bin/env ...' shebang: {rel_posix}")
        if bash_bin:
            res = run([bash_bin, "-n", str(sh_file)], timeout=15, quiet=quiet)
            if res.returncode != 0:
                errors.append(f"Shell syntax error in {rel_posix}:\n{res.stderr.strip()}")
    return errors


def _check_assert_weakening(test_diff: str) -> list[str]:
    assert_pat = r"(?:assert\b|pytest\.raises\b)"
    removed = len(re.findall(rf"^-\s*(?:with\s+)?{assert_pat}", test_diff, re.MULTILINE))
    added = len(re.findall(rf"^\+\s*(?:with\s+)?{assert_pat}", test_diff, re.MULTILINE))
    if removed > added:
        return [
            f"Assertion weakening detected in tests/: removed {removed} checks vs added {added}"
        ]
    return []


def check_anti_cheat(base_ref: str, *, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    diff_res = run(["git", "diff", base_ref, "--", "src/", "tests/"], quiet=quiet)
    if diff_res.returncode == 0:
        for pattern, msg in DIFF_ANTI_CHEAT:
            if re.search(pattern, diff_res.stdout, re.MULTILINE):
                errors.append(f"Anti-cheat rule triggered: {msg}")
    test_diff = run(["git", "diff", base_ref, "--", "tests/"], quiet=quiet)
    if test_diff.returncode == 0:
        errors.extend(_check_assert_weakening(test_diff.stdout))
    return errors


def _count_yellow_zone_lines(*, quiet: bool = False) -> int:
    stat_res = run(["git", "diff", "--numstat", "origin/dev", "--", "src/"], quiet=quiet)
    total = 0
    for line in stat_res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= MIN_NUMSTAT_PARTS and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard", "src/"], quiet=quiet
    ).stdout
    for rel_str in untracked.splitlines():
        p = ROOT / rel_str
        if p.is_file():
            total += len(p.read_text(encoding="utf-8", errors="replace").splitlines())
    return total


def resolve_current_branch(*, quiet: bool = False) -> str:
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=quiet).stdout.strip()
    if branch == "HEAD":
        return os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME") or branch
    return branch


def check_nightly_boundaries(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    branch = resolve_current_branch(quiet=quiet)
    if not branch.startswith("nightly/"):
        errors.append(f"Nightly mode requires 'nightly/*' branch, got '{branch}'")
    ancestor_res = run(["git", "merge-base", "--is-ancestor", "origin/dev", "HEAD"], quiet=quiet)
    if ancestor_res.returncode != 0:
        errors.append("Branch is not based on latest origin/dev; run git fetch && recreate branch")
    changed = run(["git", "diff", "--name-only", "origin/dev"], quiet=quiet).stdout.splitlines()
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"], quiet=quiet).stdout
    for rel_path in [*changed, *untracked.splitlines()]:
        if is_red_zone(rel_path):
            errors.append(
                f"RED ZONE violation: {rel_path} cannot be modified/added in nightly mode"
            )
    fixtures_cmd = [
        "git",
        "diff",
        "--diff-filter=MD",
        "--name-only",
        "origin/dev",
        "--",
        "tests/fixtures/",
    ]
    if run(fixtures_cmd, quiet=quiet).stdout.strip():
        errors.append("Golden fixtures violation: modifying/deleting tests/fixtures/* is forbidden")
    del_cmd = ["git", "diff", "--diff-filter=D", "--name-only", "origin/dev", "--", "tests/"]
    if run(del_cmd, quiet=quiet).stdout.strip():
        errors.append("Test deletion violation: deleting existing files under tests/ is forbidden")
    total_changed = _count_yellow_zone_lines(quiet=quiet)
    if total_changed > MAX_NIGHTLY_YELLOW_CHANGED_LINES:
        errors.append(
            f"Yellow zone diff limit exceeded ({total_changed} > "
            f"{MAX_NIGHTLY_YELLOW_CHANGED_LINES} lines)"
        )
    return branch, errors


def _read_attempts() -> dict[str, int]:
    if not ATTEMPTS_FILE.exists():
        return {}
    try:
        raw = json.loads(ATTEMPTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}


def update_circuit_breaker(branch: str, *, passed: bool) -> int:
    data = _read_attempts()
    data[branch] = 0 if passed else data.get(branch, 0) + 1
    ATTEMPTS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data[branch]


def compute_code_tree_hash(*, quiet: bool = True) -> str:
    """Hash git tree/blob IDs of code/test/guard targets (immune to docs/ commits)."""
    parts: list[str] = []
    for target in CODE_TREE_TARGETS:
        res = run(["git", "rev-parse", f"HEAD:{target}"], quiet=quiet)
        obj = res.stdout.strip() if res.returncode == 0 else "missing"
        parts.append(f"{target}={obj}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def compute_proof_signature(code_tree: str, dirty: int, mode: str, tests: str, cov: str) -> str:
    payload = f"clip-atlas-v3|{code_tree}|{dirty}|{mode}|{tests}|{cov}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _check_code_tree_cleanliness() -> list[str]:
    status = run(
        ["git", "status", "--porcelain", "--", *CODE_TREE_TARGETS],
        quiet=True,
    )
    if status.returncode == 0 and status.stdout.strip():
        return [f"Uncommitted changes in code_tree targets:\n{status.stdout.strip()}"]
    return []


def verify_proof_in_file(
    doc_path: Path,
    *,
    expected_code_tree: str | None = None,
    expected_modes: set[str] | None = None,
) -> list[str]:
    if not doc_path.exists():
        return [f"Proof document not found: {doc_path}"]
    text = doc_path.read_text(encoding="utf-8")
    matches = list(PROOF_REGEX.finditer(text))
    if not matches:
        return [f"No canonical v3 GUARD_PROOF found in {doc_path}"]
    m = matches[-1]
    dirty = int(m.group("dirty"))
    code_tree = m.group("code_tree")
    mode = m.group("mode")
    tests = m.group("tests")
    cov = m.group("cov")
    sig = m.group("sig")
    errors: list[str] = []
    if dirty != 0:
        errors.append(f"GUARD_PROOF has dirty={dirty} (must be 0)")
    if expected_modes is not None and mode not in expected_modes:
        errors.append(f"GUARD_PROOF mode '{mode}' not allowed (expected {sorted(expected_modes)})")
    expected_sig = compute_proof_signature(code_tree, dirty, mode, tests, cov)
    if sig != expected_sig:
        errors.append(f"GUARD_PROOF signature mismatch (got {sig}, expected {expected_sig})")
    if expected_code_tree is None:
        errors.extend(_check_code_tree_cleanliness())
        actual_tree = compute_code_tree_hash()
    else:
        actual_tree = expected_code_tree
    if code_tree != actual_tree:
        errors.append(
            f"GUARD_PROOF code_tree mismatch (recorded={code_tree}, actual={actual_tree})"
        )
    return errors


def _run_quality_commands(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    pytest_out = ""
    cmds = [
        [sys.executable, "-m", "ruff", "check", "."],
        [sys.executable, "-m", "ruff", "format", "--check", "."],
        [sys.executable, "-m", "mypy", "src", "tests", "scripts/guard.py"],
        [sys.executable, "-m", "pytest", "--cov=clip_atlas", "--cov-branch", "--cov-fail-under=93"],
    ]
    for cmd in cmds:
        res = run(cmd, quiet=quiet)
        if "pytest" in cmd:
            pytest_out = res.stdout
        if res.returncode != 0:
            tail = (res.stdout + "\n" + res.stderr).strip()[-1200:]
            errors.append(f"Command failed: {' '.join(cmd)}\n{tail}")
    return pytest_out, errors


def _resolve_dev_base_ref(*, quiet: bool = False) -> str | None:
    if run(["git", "rev-parse", "--verify", "origin/dev"], quiet=quiet).returncode == 0:
        return "origin/dev"
    if run(["git", "rev-parse", "--verify", "HEAD"], quiet=quiet).returncode == 0:
        return "HEAD"
    return None


def _collect_mode_errors(mode: str, *, quiet: bool = False) -> tuple[str, list[str]]:
    if mode in {"nightly", "ci-nightly"}:
        branch, errors = check_nightly_boundaries(quiet=quiet)
        errors.extend(check_anti_cheat("origin/dev", quiet=quiet))
        return branch, errors
    base_ref = _resolve_dev_base_ref(quiet=quiet)
    if not base_ref:
        return "", []
    errors = check_anti_cheat(base_ref, quiet=quiet)
    red_touched = [
        p
        for p in run(["git", "diff", "--name-only", base_ref], quiet=quiet).stdout.splitlines()
        if is_red_zone(p)
    ]
    if red_touched and not quiet:
        print(f"[NOTICE] Red-zone files modified in dev (record ADR): {red_touched}")
    return "", errors


def build_guard_proof(mode: str, pytest_out: str) -> str:
    sha = run(["git", "rev-parse", "--short", "HEAD"], quiet=True).stdout.strip() or "uncommitted"
    dirty = 1 if run(["git", "status", "--porcelain"], quiet=True).stdout.strip() else 0
    code_tree = compute_code_tree_hash(quiet=True)
    passed_match = re.search(r"(\d+)\s+passed", pytest_out)
    cov_match = re.search(r"TOTAL\s+.*?(\d+%)", pytest_out)
    passed_count = passed_match.group(1) if passed_match else "?"
    cov_pct = cov_match.group(1) if cov_match else "?"
    utc_now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = compute_proof_signature(code_tree, dirty, mode, passed_count, cov_pct)
    return (
        f"GUARD_PROOF: sha={sha} | code_tree={code_tree} | dirty={dirty} | "
        f"mode={mode} | utc={utc_now} | tests={passed_count} | "
        f"branch_cov={cov_pct} | sig={sig}"
    )


def _preflight_circuit_breaker(mode: str) -> int | None:
    if mode != "nightly":
        return None
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=True).stdout.strip()
    attempts = _read_attempts().get(branch, 0)
    if attempts >= MAX_NIGHTLY_ATTEMPTS:
        print(
            f"[CIRCUIT_BREAKER_OPEN] Branch '{branch}' already reached "
            f"{attempts}/{MAX_NIGHTLY_ATTEMPTS} failures. Rollback src/ and escalate."
        )
        return EXIT_CIRCUIT_BREAKER
    return None


def _handle_verify_only(doc_path: Path, *, as_json: bool) -> int:
    proof_errors = verify_proof_in_file(doc_path)
    if as_json:
        print(json.dumps({"ok": not proof_errors, "errors": proof_errors}, indent=2))
    elif proof_errors:
        for err in proof_errors:
            print(f"[FAIL] {err}")
    else:
        print(f"[PASS] Canonical GUARD_PROOF verified in {doc_path}")
    return 1 if proof_errors else 0


def _emit_failure(mode: str, branch: str, errors: list[str], *, as_json: bool) -> int:
    is_nightly = mode == "nightly" and bool(branch)
    attempts = update_circuit_breaker(branch, passed=False) if is_nightly else 0
    if as_json:
        payload = {"ok": False, "mode": mode, "attempts": attempts, "errors": errors}
        print(json.dumps(payload, indent=2))
    else:
        print("\n=== GUARD FAILED ===")
        for err in errors:
            print(f"[FAIL] {err}")
        if is_nightly:
            print(f"[NIGHTLY_ATTEMPT] {attempts}/{MAX_NIGHTLY_ATTEMPTS}")
            if attempts >= MAX_NIGHTLY_ATTEMPTS:
                print("[CIRCUIT_BREAKER_OPEN] Max attempts reached. Run `git checkout -- src/`.")
    return EXIT_CIRCUIT_BREAKER if attempts >= MAX_NIGHTLY_ATTEMPTS else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="clip-atlas v3.4 mechanical guard")
    parser.add_argument("--mode", choices=["dev", "nightly", "ci-nightly"], default="dev")
    parser.add_argument("--verify-proof", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    if args.verify_proof and args.mode == "dev":
        return _handle_verify_only(args.verify_proof, as_json=args.as_json)

    blocked = _preflight_circuit_breaker(args.mode)
    if blocked is not None:
        return blocked

    quiet = args.as_json
    branch, errors = _collect_mode_errors(args.mode, quiet=quiet)
    errors.extend(check_python_architecture())
    errors.extend(check_frontend_templates(quiet=quiet))
    errors.extend(check_shell_scripts(quiet=quiet))
    if args.verify_proof:
        allowed_modes = {"nightly", "ci-nightly"} if args.mode == "ci-nightly" else None
        errors.extend(verify_proof_in_file(args.verify_proof, expected_modes=allowed_modes))
    pytest_out, cmd_errors = _run_quality_commands(quiet=quiet)
    errors.extend(cmd_errors)

    if errors:
        return _emit_failure(args.mode, branch, errors, as_json=args.as_json)

    if args.mode == "nightly" and branch:
        update_circuit_breaker(branch, passed=True)
    proof = build_guard_proof(args.mode, pytest_out)
    if args.as_json:
        print(json.dumps({"ok": True, "mode": args.mode, "proof": proof}, indent=2))
    else:
        print("\n=== GUARD PASSED ===")
        print(proof)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
