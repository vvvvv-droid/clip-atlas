from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from guard_checks import (
    MAX_CSS_LINES,
    MAX_HTML_LINES,
    MAX_JS_FUNC_LINES,
    MAX_JS_LINES,
    ROOT,
    run,
)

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
    n, i, newlines = len(text), start + 1, 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            newlines += 1
        if ch == "\\" and i + 1 < n:
            newlines += int(text[i + 1] == "\n")
            i += 2
            continue
        if ch == quote:
            return '""' + ("\n" * newlines), i + 1
        i += 1
    return '""' + ("\n" * newlines), n


def _consume_template_expr(text: str, start: int) -> tuple[str, int]:
    n, i, depth = len(text), start, 1
    parts: list[str] = [" ("]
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
    n, i, parts = len(text), start + 1, ['""']
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            parts.append("\n" if text[i + 1] == "\n" else "")
            i += 2
            continue
        if ch == "`":
            return "".join(parts), i + 1
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            expr_txt, i = _consume_template_expr(text, i + 2)
            parts.append(expr_txt)
            continue
        parts.append("\n" if ch == "\n" else "")
        i += 1
    return "".join(parts), n


def _consume_regex_literal(text: str, start: int) -> int:
    n, i, in_class = len(text), start + 1, False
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
    i, n = 0, len(text)
    while i < n:
        two, ch = text[i : i + 2], text[i]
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


def _check_js_func_lengths(name: str, sanitized: str) -> list[str]:
    errs: list[str] = []
    matches = [*JS_FUNC_RE.finditer(sanitized), *JS_ARROW_FUNC_RE.finditer(sanitized)]
    for match in matches:
        fn_name = match.group(1)
        start_idx = match.end() - 1
        start_line = sanitized.count("\n", 0, match.start()) + 1
        depth, end_idx = 0, start_idx
        for idx in range(start_idx, len(sanitized)):
            if sanitized[idx] == "{":
                depth += 1
            elif sanitized[idx] == "}":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        span = sanitized.count("\n", 0, end_idx) + 1 - start_line + 1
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
        f"const fs=require('fs'),vm=require('vm');for(const p of {paths_json})"
        "{new vm.Script(fs.readFileSync(p,'utf8'),{filename:p});}"
    )
    res = run(["node", "-e", script], timeout=30, quiet=quiet)
    return [f"JS syntax verification failed:\n{res.stderr.strip()}"] if res.returncode != 0 else []


def _check_style_css(style_css: Path) -> list[str]:
    if not style_css.exists():
        return []
    css_text = style_css.read_text(encoding="utf-8")
    css_lines = len(css_text.splitlines())
    errs = (
        [f"style.css line limit exceeded ({css_lines} > {MAX_CSS_LINES})"]
        if css_lines > MAX_CSS_LINES
        else []
    )
    errs.extend(
        f"CSS offline violation in style.css: {msg}"
        for pattern, msg in FORBIDDEN_CSS_PATTERNS
        if re.search(pattern, css_text, re.IGNORECASE)
    )
    return errs


def _check_html_and_css(tpl_dir: Path) -> tuple[set[str], str, list[str]]:
    errors: list[str] = []
    html_text, html_ids = "", set[str]()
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
                r"\{%.*?%\}|\{\{\s*[A-Za-z0-9_.\s|]+\}\}", "", match.group(1), flags=re.DOTALL
            ).strip()
            if body:
                errors.append("base.html contains inline JS logic; move all logic to js/*.js")
    errors.extend(_check_style_css(tpl_dir / "style.css"))
    return html_ids, html_text, errors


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
    js_sources: dict[str, str] = {}
    for js_file in js_files:
        content = js_file.read_text(encoding="utf-8")
        js_sources[js_file.name] = content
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
    errors.extend(check_js_module_contracts(js_sources))
    return errors
