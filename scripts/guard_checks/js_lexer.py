from __future__ import annotations

REGEX_PREV_CHARS = set("=(:,![&|?{};")
REGEX_PREV_KEYWORDS = {"return", "typeof", "void", "delete", "throw", "case", "in", "of"}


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
