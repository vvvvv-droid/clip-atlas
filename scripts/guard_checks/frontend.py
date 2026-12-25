from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from guard_checks import MAX_JS_FUNC_LINES, MAX_JS_LINES, ROOT, run
from guard_checks.html_audit import check_html_and_css
from guard_checks.html_audit import check_html_content as check_html_content
from guard_checks.js_lexer import (
    decode_js_escapes,
    js_func_length_errors,
    strip_js_comments_and_strings,
)

FORBIDDEN_JS_PATTERNS: list[tuple[str, str]] = [
    (r"\bcrypto\s*\.\s*subtle\b", "crypto.subtle is unavailable under file://"),
    (r"\.\s*(innerHTML|outerHTML|srcdoc)\s*\+?=(?!=)", "Direct innerHTML/outerHTML/srcdoc (XSS)"),
    (r"Object\s*\.\s*assign\s*\([^;]*?\b(innerHTML|outerHTML|srcdoc)\s*:", "Object.assign XSS"),
    (r"\.\s*insertAdjacentHTML\s*\(", "insertAdjacentHTML is forbidden (XSS risk)"),
    (r"\.\s*createContextualFragment\s*\(", "createContextualFragment is forbidden (XSS risk)"),
    (r"\b(eval|Function)\s*\(", "Forbidden dynamic JS execution"),
    (r"\bdocument\s*\.\s*(write|writeln|open)\s*\(", "Forbidden dynamic JS execution"),
    (r"\(\s*0\s*,\s*(eval|Function)\s*\)", "Indirect eval/Function is forbidden"),
    (r"\(\s*(eval|Function)\s*\)\s*\(", "Indirect eval/Function is forbidden"),
    (r"\bReflect\s*\.\s*construct\s*\(\s*Function\b", "Reflect.construct(Function) is forbidden"),
    (r"\bnew\s+(Function|DOMParser)\s*\(", "Forbidden dynamic Function/DOMParser constructor"),
    (r"\bset(?:Timeout|Interval)\s*\(\s*\"\"", "String-based setTimeout/setInterval is forbidden"),
    (r"\b(?:fetch|sendBeacon)\s*\(|\bimport\s*\(", "fetch/sendBeacon/dynamic import forbidden"),
    (r"\b(?:XMLHttpRequest|WebSocket|EventSource)\b", "XHR/WebSocket/EventSource is forbidden"),
    (
        r"\.\s*on(?:click|dblclick|mouse\w+|key\w+|change|input|submit|focus|blur|load|error|"
        r"scroll|wheel|contextmenu|drag\w*|touch\w*)\s*=(?!=)",
        "Direct DOM .on* event property assignment forbidden (use addEventListener)",
    ),
    (r"=\s*(?:window\s*\.\s*|globalThis\s*\.\s*)?(?:eval|Function)\b(?!\s*\()", "Aliased eval"),
    (r"=\s*Object\s*\.\s*assign\b(?!\s*\()", "Aliased Object.assign is forbidden"),
    (r"\bvar\s+", "Use const/let instead of var"),
    (r"(?<![=!])==(?!=)|(?<![=!])!=(?!=)", "Use strict === / !== instead of == / !="),
    (r"\bconsole\s*\.\s*(?:log|debug|info|warn)\s*\(", "Remove console debugging statements"),
]
FORBIDDEN_RAW_JS_PATTERNS: list[tuple[str, str]] = [
    (r"\.\s*setAttribute\s*\(\s*['\"`](on[a-z]+|srcdoc)['\"`]", "setAttribute on*/srcdoc"),
    (
        r"""\[\s*['"`](?:(?:inner|outer)HTML|srcdoc|eval|Function|insertAdjacentHTML|"""
        r"""createContextualFragment|write|writeln|DOMParser)['"`]\s*\]""",
        "Bracket XSS",
    ),
    (r"""\[\s*['"`](fetch|sendBeacon|XMLHttpRequest|WebSocket)['"`]\s*\]""", "Bracket network"),
    (r"""\[\s*['"`](?:inner|outer|src|eval|Func|fetch)['"`]\s*\+""", "Concat bracket XSS"),
    (
        r"""(?:Object\s*\.\s*assign|defineProperty|Reflect\s*\.\s*set)\s*\([^;]{0,300}?"""
        r"""['"`](?:innerHTML|outerHTML|srcdoc)['"`]""",
        "Quoted innerHTML/outerHTML/srcdoc key assignment is forbidden",
    ),
    (r"""['"`]\s*(?:javascript|vbscript)\s*:""", "javascript:/vbscript: URI literal is forbidden"),
    (r"""['"`]\s*data\s*:\s*text/html""", "data:text/html URI literal is forbidden (XSS risk)"),
]
GET_BY_ID_RE = re.compile(r"""document\.getElementById\(\s*["']([A-Za-z0-9_-]+)["']\s*\)""")
CA_EXPORT_RE = re.compile(r"\bCA\.([A-Za-z0-9_$]+)\s*=\s*\{([^}]*)\}", re.DOTALL)
CA_REF_RE = re.compile(r"\bCA\.([A-Za-z0-9_$]+)\.([A-Za-z0-9_$]+)\b")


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
        errors.append(f"JS module {name}: isomorphic IIFE required (window+globalThis)")
    for pattern, msg in FORBIDDEN_RAW_JS_PATTERNS:
        if re.search(pattern, decode_js_escapes(content), re.IGNORECASE):
            errors.append(f"JS security violation in {name}: {msg}")
    sanitized = decode_js_escapes(strip_js_comments_and_strings(content))
    for pattern, msg in FORBIDDEN_JS_PATTERNS:
        if re.search(pattern, sanitized):
            errors.append(f"JS policy violation in {name}: {msg}")
    errors.extend(js_func_length_errors(name, sanitized, MAX_JS_FUNC_LINES))
    return errors


def _batch_verify_js_syntax(js_files: list[Path], *, quiet: bool = False) -> list[str]:
    if not js_files:
        return []
    paths_json = json.dumps([p.as_posix() for p in js_files])
    script = (
        "const fs = require('fs'), vm = require('vm');"
        f"for (const p of {paths_json}) "
        "{ new vm.Script(fs.readFileSync(p, 'utf8'), { filename: p }); }"
    )
    res = run(["node", "-e", script], timeout=30, quiet=quiet)
    if res.returncode != 0:
        return [f"JS syntax verification failed:\n{res.stderr.strip()}"]
    return []


def check_js_module_contracts(js_sources: dict[str, str]) -> list[str]:
    """Verify every CA.<module>.<member> call resolves to an exported member."""
    exports: dict[str, set[str]] = {}
    sanitized_map = {n: strip_js_comments_and_strings(c) for n, c in js_sources.items()}
    for sanitized in sanitized_map.values():
        for match in CA_EXPORT_RE.finditer(sanitized):
            keys = (tok.split(":")[0].strip() for tok in match.group(2).split(","))
            members = {key for key in keys if key.isidentifier()}
            exports.setdefault(match.group(1), set()).update(members)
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
    html_ids, html_text, errors = check_html_and_css(tpl_dir)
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
                        f"DOM ID mismatch in {js_file.name}: '#{dom_id}' not in base.html"
                    )
        if builder_text and js_file.name not in builder_text:
            errors.append(f"Orphan JS module not loaded by builder.py: {js_file.name}")
        if html_text and f"js_{js_file.stem}" not in html_text:
            errors.append(f"Orphan JS module not injected in base.html: js_{js_file.stem}")
    js_sources = {p.name: p.read_text(encoding="utf-8") for p in js_files}
    errors.extend(check_js_module_contracts(js_sources))
    return errors
