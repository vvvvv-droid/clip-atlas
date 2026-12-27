from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

from guard_checks import MAX_CSS_LINES, MAX_HTML_LINES

FORBIDDEN_HTML_PATTERNS: list[tuple[str, str]] = [
    (r"\bon[a-z]+\s*=", "Inline HTML event handler attribute forbidden"),
    (r"""(?:href|src|action|data)\s*=\s*['"]?\s*(?:javascript|vbscript)\s*:""", "JS URI forbidden"),
    (r"""(href|src|action|poster|srcset)\s*=\s*['"]?\s*(https?:)?//""", "External URL forbidden"),
    (r"""<meta[^>]*http-equiv\s*=\s*['"]?refresh""", "meta refresh is forbidden"),
    (r"\b(?:srcdoc|ping)\s*=", "srcdoc/ping attribute is forbidden"),
]
FORBIDDEN_CSS_PATTERNS: list[tuple[str, str]] = [
    (r"@import\b", "@import forbidden in offline style.css"),
    (r"url\(\s*['\"]?(?:https?:)?//", "External URL forbidden in offline style.css"),
]
HTML_ID_RE = re.compile(r"""\bid\s*=\s*["']([A-Za-z0-9_-]+)["']""")

_URL_ATTRS = {
    "action",
    "background",
    "cite",
    "data",
    "formaction",
    "href",
    "manifest",
    "ping",
    "poster",
    "src",
    "xlink:href",
}
_BAD_URL_PREFIXES = (
    "javascript:",
    "vbscript:",
    "data:text/html",
    "data:text/javascript",
    "data:application/javascript",
    "data:image/svg+xml",
    "http:",
    "https:",
    "//",
)
_WEBP_DATA_URI_RE = re.compile(r"data:image/webp;base64,[A-Za-z0-9+/=]+")
_SRCSET_DESC_RE = re.compile(r"\s+\d+(?:\.\d+)?[wx]\s*$", re.IGNORECASE)


def _has_unsafe_srcset(value: str) -> bool:
    safe_val = _WEBP_DATA_URI_RE.sub("data:image/webp;base64;BLOB", value)
    for entry in safe_val.split(","):
        candidate = _SRCSET_DESC_RE.sub("", entry.strip())
        compact = re.sub(r"[\x00-\x20]+", "", candidate).lower()
        if compact.startswith(_BAD_URL_PREFIXES):
            return True
    return False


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


class _HtmlAuditParser(HTMLParser):
    """Check decoded attributes (entities resolved, duplicates preserved)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pairs = [(name.lower(), value or "") for name, value in attrs]
        if tag == "meta" and any(
            n == "http-equiv" and v.strip().lower() == "refresh" for n, v in pairs
        ):
            self.errors.append("HTML security violation in base.html: meta refresh is forbidden")
        for name, value in pairs:
            compact = re.sub(r"[\x00-\x20]+", "", value).lower()
            if (name.startswith("on") and name[2:]) or name in {"srcdoc", "ping"}:
                self.errors.append(f"HTML security violation in base.html: {name} attribute")
            elif name in _URL_ATTRS and compact.startswith(_BAD_URL_PREFIXES):
                self.errors.append(f"HTML security violation in base.html: unsafe {name} URL")
            elif name == "srcset" and _has_unsafe_srcset(value):
                self.errors.append("HTML security violation in base.html: unsafe srcset URL")

    handle_startendtag = handle_starttag


def check_html_content(html_text: str) -> list[str]:
    errors = [
        f"HTML security violation in base.html: {msg}"
        for pattern, msg in FORBIDDEN_HTML_PATTERNS
        if re.search(pattern, html_text, re.IGNORECASE)
    ]
    parser = _HtmlAuditParser()
    parser.feed(html_text)
    parser.close()
    errors.extend(parser.errors)
    script_re = r"<script\b([^>]*)>(.*?)</script\s*>"
    for match in re.finditer(script_re, html_text, re.DOTALL | re.IGNORECASE):
        types = re.findall(r"type\s*=\s*[\"']([^\"']*)[\"']", match.group(1), re.IGNORECASE)
        if types == ["application/json"]:
            continue
        body = re.sub(
            r"\{%.*?%\}|\{\{\s*[A-Za-z0-9_.\s|]+\}\}", "", match.group(2), flags=re.DOTALL
        ).strip()
        if body:
            errors.append("base.html contains inline JS logic; move all logic to js/*.js")
    if re.search(r"<style\b[^>]*>.*?(?:@import|url\s*\()", html_text, re.DOTALL | re.IGNORECASE):
        errors.append("HTML security violation in base.html: inline <style> external ref")
    return errors


def check_html_and_css(tpl_dir: Path) -> tuple[set[str], str, list[str]]:
    errors: list[str] = []
    html_text = ""
    html_ids: set[str] = set()
    base_html = tpl_dir / "base.html"
    if base_html.exists():
        html_text = base_html.read_text(encoding="utf-8")
        html_ids = set(HTML_ID_RE.findall(html_text))
        if len(html_text.splitlines()) > MAX_HTML_LINES:
            errors.append(f"base.html line limit exceeded (> {MAX_HTML_LINES})")
        errors.extend(check_html_content(html_text))
    errors.extend(_check_style_css(tpl_dir / "style.css"))
    return html_ids, html_text, errors
