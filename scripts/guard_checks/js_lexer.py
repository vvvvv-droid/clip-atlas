from __future__ import annotations

import re

# Safe side is division (do not strip): "}" may end an object literal being
# divided (({} / 2, ...)), and "of" is a valid identifier, so neither forces
# a regex. Reserved keywords below cannot be identifiers, but they can be
# property names (obj.return / 2), which is also division.
REGEX_PREV_CHARS = set("=(:,![&|?{;")
REGEX_PREV_KEYWORDS = {"return", "typeof", "void", "delete", "throw", "case", "in"}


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
        if text[k + 1 : j + 1] not in REGEX_PREV_KEYWORDS:
            return False
        while k >= 0 and text[k] in " \t\r\n":
            k -= 1
        return k < 0 or text[k] != "."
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
        two = text[i : i + 2]
        c = text[i]
        if two == "//":
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue
        if two == "/*":
            end = text.find("*/", i + 2)
            chunk = text[i:] if end == -1 else text[i : end + 2]
            parts.append("\n" * chunk.count("\n"))
            i = n if end == -1 else end + 2
            continue
        if c in {"'", '"'}:
            sub, i = _consume_quoted(text, i, c)
            parts.append(sub)
            continue
        if c == "`":
            sub, i = _consume_template_literal(text, i)
            parts.append(sub)
            continue
        if c == "/" and _is_regex_start(text, i):
            parts.append('""')
            i = _consume_regex_literal(text, i)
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


# Identifier/string escapes (inner\u0048TML, "inner\x48TML") must not hide a
# forbidden name; decode before matching. (?<!\\) keeps "\\u0048" literal text.
_ESCAPE_RE = re.compile(r"(?<!\\)\\(?:u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2}))")
_MAX_CODEPOINT = 0x10FFFF


def _unescape(match: re.Match[str]) -> str:
    code = int(next(group for group in match.groups() if group is not None), 16)
    return chr(code) if code <= _MAX_CODEPOINT else match.group(0)


def decode_js_escapes(text: str) -> str:
    return _ESCAPE_RE.sub(_unescape, text)


_JS_FUNC_RE = re.compile(r"\b(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\([^)]*\)\s*\{")
_JS_ARROW_FUNC_RE = re.compile(
    r"\b(?:const|let)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z0-9_$]+)\s*=>\s*\{"
)


def js_func_length_errors(name: str, sanitized: str, max_lines: int) -> list[str]:
    errs: list[str] = []
    matches = [*_JS_FUNC_RE.finditer(sanitized), *_JS_ARROW_FUNC_RE.finditer(sanitized)]
    for match in matches:
        start_idx = match.end() - 1
        start_line = sanitized.count("\n", 0, match.start()) + 1
        depth = 0
        end_idx = start_idx
        for idx in range(start_idx, len(sanitized)):
            depth += (sanitized[idx] == "{") - (sanitized[idx] == "}")
            if depth == 0:
                end_idx = idx
                break
        span = sanitized.count("\n", 0, end_idx) + 1 - start_line + 1
        if span > max_lines:
            errs.append(
                f"JS function '{match.group(1)}' exceeds {max_lines} lines ({span}) in {name}"
            )
    return errs
