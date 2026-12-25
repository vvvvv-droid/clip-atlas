from __future__ import annotations

import re

# Safe side is division (do not strip): "}" may end an object literal being
# divided (({} / 2, ...)), and "of" is a valid identifier, so neither forces
# a regex. Reserved keywords below cannot be identifiers, but they can be
# property names (obj.return / 2), which is also division.
REGEX_PREV_CHARS = set("=(:,![&|?{;~^<>%*")
REGEX_PREV_KEYWORDS = frozenset({"return", "typeof", "void", "delete", "throw", "case", "in"}) | {
    "else",
    "do",
    "new",
    "instanceof",
}
PAREN_STMT_KEYWORDS = frozenset({"if", "while", "for", "with"})
BLOCK_PAREN_KEYWORDS = frozenset({"if", "while", "for", "with", "catch", "switch"})
BLOCK_WORD_KEYWORDS = frozenset({"else", "do", "try", "finally"})


def _skip_ws_back(text: str, idx: int) -> int:
    while idx >= 0 and text[idx] in " \t\r\n":
        idx -= 1
    return idx


def _find_matching_open(text: str, close_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for i in range(close_idx, -1, -1):
        ch = text[i]
        if ch == close_ch:
            depth += 1
        elif ch == open_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _prev_ident(text: str, idx: int) -> tuple[str, int]:
    j = _skip_ws_back(text, idx)
    if j < 0 or not (text[j].isalnum() or text[j] in "_$"):
        return "", -1
    k = j
    while k >= 0 and (text[k].isalnum() or text[k] in "_$"):
        k -= 1
    before = _skip_ws_back(text, k)
    if before >= 0 and text[before] == ".":
        return "", -1
    return text[k + 1 : j + 1], before


def _is_stmt_boundary(text: str, idx: int) -> bool:
    return idx < 0 or text[idx] in ";{}"


def _is_func_decl_before_paren(text: str, before_paren: int) -> bool:
    word, before_w = _prev_ident(text, before_paren)
    if not word:
        return False
    if word != "function":
        word, before_w = _prev_ident(text, before_w)
        if word != "function":
            return False
    if _is_stmt_boundary(text, before_w):
        return True
    prev_word, before_async = _prev_ident(text, before_w)
    return prev_word == "async" and _is_stmt_boundary(text, before_async)


def _is_block_stmt_close(stripped: str, close_brace: int) -> bool:
    open_brace = _find_matching_open(stripped, close_brace, "{", "}")
    if open_brace < 0:
        return False
    prev = _skip_ws_back(stripped, open_brace - 1)
    if _is_stmt_boundary(stripped, prev):
        return True
    if stripped[prev] == ")":
        open_paren = _find_matching_open(stripped, prev, "(", ")")
        if open_paren < 0:
            return False
        word, _ = _prev_ident(stripped, open_paren - 1)
        return word in BLOCK_PAREN_KEYWORDS or _is_func_decl_before_paren(stripped, open_paren - 1)
    word, _ = _prev_ident(stripped, prev)
    return word in BLOCK_WORD_KEYWORDS


def _is_regex_start(stripped: str) -> bool:
    j = _skip_ws_back(stripped, len(stripped) - 1)
    if j < 0 or stripped[j] in REGEX_PREV_CHARS:
        return True
    ch = stripped[j]
    if ch in "+-":
        return j == 0 or stripped[j - 1] != ch
    if ch == ")":
        open_paren = _find_matching_open(stripped, j, "(", ")")
        return open_paren > 0 and _prev_ident(stripped, open_paren - 1)[0] in PAREN_STMT_KEYWORDS
    if ch == "}":
        return _is_block_stmt_close(stripped, j)
    if ch.isalpha() or ch == "_":
        return _prev_ident(stripped, j)[0] in REGEX_PREV_KEYWORDS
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
            expr_txt, i = _strip_js_segment(text, i + 2, stop_on_brace=True)
            parts.append(" (" + expr_txt + ") ")
            continue
        if ch == "\n":
            parts.append("\n")
        i += 1
    return "".join(parts), n


def _strip_js_segment(text: str, start: int, *, stop_on_brace: bool) -> tuple[str, int]:
    out: list[str] = []
    i, n, depth = start, len(text), 1
    while i < n:
        two, ch = text[i : i + 2], text[i]
        if two == "//":
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue
        if two == "/*":
            end = text.find("*/", i + 2)
            chunk = text[i:] if end == -1 else text[i : end + 2]
            out.append("\n" * chunk.count("\n"))
            i = n if end == -1 else end + 2
            continue
        if ch in {"'", '"'}:
            repl, i = _consume_quoted(text, i, ch)
            out.append(repl)
            continue
        if ch == "`":
            repl, i = _consume_template_literal(text, i)
            out.append(repl)
            continue
        if ch == "/" and _is_regex_start("".join(out)):
            out.append('""')
            i = _consume_regex_literal(text, i)
            continue
        if stop_on_brace:
            depth += (ch == "{") - (ch == "}")
            if depth == 0:
                return "".join(out), i + 1
        out.append(ch)
        i += 1
    return "".join(out), i


def strip_js_comments_and_strings(text: str) -> str:
    """Deterministic JS lexer preserving line numbers without misparsing division '/'."""
    stripped, _ = _strip_js_segment(text, 0, stop_on_brace=False)
    return stripped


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
