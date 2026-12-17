from __future__ import annotations

import functools
import json
import logging
import re
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, Template
from pydantic import ValidationError

from clip_atlas.errors import AuditError
from clip_atlas.schema import MAX_HTML_BYTES as MAX_HTML_BYTES
from clip_atlas.schema import AtlasDocument

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
MIN_NAMED_CHAPTER_RATIO = 0.5
ATLAS_DATA_RE = re.compile(
    r'<script\s+id="atlas-data"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
ATLAS_NOTES_RE = re.compile(
    r'<script\s+id="atlas-user-notes"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)
JSON_SCRIPT_TYPE_RE = re.compile(r"""\btype\s*=\s*["']application/json["']""", re.IGNORECASE)
MAX_INLINE_JS_SCRIPTS = 5
ACTIVE_URI_ATTRS = frozenset(
    {"href", "src", "action", "data", "xlink:href", "formaction", "poster"}
)
ACTIVE_URI_SCHEME_RE = re.compile(
    r"^(?:javascript|vbscript):|"
    r"^data:(?:text/html|text/javascript|application/javascript|image/svg\+xml)",
    re.IGNORECASE,
)
URI_CONTROL_RE = re.compile(r"[\x00-\x20\u00a0]+")
WEBP_DATA_URI_RE = re.compile(r"data:image/webp;base64,[A-Za-z0-9+/=]+")
EXTERNAL_REF_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"<script[^>]+src\s*=\s*[\"']?(?:https?:)?//", re.IGNORECASE),
        "External <script src>",
    ),
    (
        re.compile(r"<link[^>]+href\s*=\s*[\"']?(?:https?:)?//", re.IGNORECASE),
        "External <link href>",
    ),
    (
        re.compile(
            r"<(?:iframe|img|audio|video|source|embed|track)[^>]+src\s*=\s*[\"']?(?:https?:)?//",
            re.IGNORECASE,
        ),
        "External media/iframe src",
    ),
    (
        re.compile(
            r"<(?:object|base|form)[^>]+(?:data|href|action)\s*=\s*[\"']?(?:https?:)?//",
            re.IGNORECASE,
        ),
        "External object/base/form URL",
    ),
    (
        re.compile(r"\b(?:poster|srcset)\s*=\s*[\"']?[^\"'>]*(?:https?:)?//", re.IGNORECASE),
        "External poster/srcset URL",
    ),
    (
        re.compile(r"<meta[^>]+http-equiv\s*=\s*[\"']?refresh", re.IGNORECASE),
        "Meta refresh redirect",
    ),
    (
        re.compile(r"@import\s+(?:url\()?[\"']?(?:https?:)?//", re.IGNORECASE),
        "External CSS @import",
    ),
    (
        re.compile(r"url\(\s*[\"']?(?:https?:)?//", re.IGNORECASE),
        "External CSS url()",
    ),
)
LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[A-Za-z0-9_.\s\\-]+"), "Windows drive path"),
    (re.compile(r"(?<![A-Za-z0-9_:/])[A-Za-z]:/[A-Za-z0-9_.\s/-]+"), "Windows POSIX drive path"),
    (re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\\\[A-Za-z0-9_.\s\\-]+"), "Escaped Windows path"),
    (re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$-]+"), "UNC path"),
    (
        re.compile(
            r"(?<![A-Za-z0-9_:/])/(?:Users|home|root|opt|mnt|tmp|var|private|Volumes|etc)/[A-Za-z0-9_.-]+"
        ),
        "POSIX local path",
    ),
    (re.compile(r"file:///[A-Za-z:/]", re.IGNORECASE), "file:/// URI leak"),
)
GENERIC_CHAPTER_RE = re.compile(r"^(?:chapter|section)\s*\d+$", re.IGNORECASE)


def escape_json_for_html(payload_json: str) -> str:
    """Safely escape JSON for embedding inside an HTML <script> block."""
    return (
        payload_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _check_embedded_json(html_text: str) -> AtlasDocument:
    matches = list(ATLAS_DATA_RE.finditer(html_text))
    if len(matches) != 1:
        raise AuditError(
            f"Expected exactly 1 <script id='atlas-data'> JSON block, found {len(matches)}."
        )
    raw_json = matches[0].group(1)
    if "<" in raw_json:
        raise AuditError("Unescaped '<' character found inside atlas-data JSON block.")
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise AuditError(f"Invalid atlas-data JSON: {exc}") from exc
    try:
        return AtlasDocument.model_validate(parsed)
    except ValidationError as exc:
        raise AuditError(f"Invalid AtlasDocument contract in atlas-data: {exc}") from exc


def _check_user_notes_json(html_text: str) -> None:
    matches = list(ATLAS_NOTES_RE.finditer(html_text))
    if len(matches) > 1:
        raise AuditError(f"Expected at most 1 atlas-user-notes JSON block, found {len(matches)}.")
    if not matches:
        return
    raw_notes = matches[0].group(1)
    if "<" in raw_notes:
        raise AuditError("Unescaped '<' character found inside atlas-user-notes JSON block.")
    try:
        parsed = json.loads(raw_notes)
    except json.JSONDecodeError as exc:
        raise AuditError(f"Invalid atlas-user-notes JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AuditError("atlas-user-notes payload must be a JSON object.")


class _MarkupSafetyParser(HTMLParser):
    """Validate real HTML tags/attributes while strictly matching script/style stack."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open_blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.open_blocks.append(tag)
        self._validate_attrs(attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            if not self.open_blocks or self.open_blocks[-1] != tag:
                raise AuditError(f"Unmatched closing </{tag}> tag detected.")
            self.open_blocks.pop()

    def _validate_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name.startswith("on"):
                raise AuditError(f"Inline HTML event handler attribute detected: {name}")
            if name in ACTIVE_URI_ATTRS and value is not None:
                normalized = URI_CONTROL_RE.sub("", value).lower()
                if ACTIVE_URI_SCHEME_RE.match(normalized):
                    raise AuditError(
                        "Active script/data URI in HTML attribute after entity normalization."
                    )


def _check_markup_xss(html_text: str) -> None:
    parser = _MarkupSafetyParser()
    parser.feed(html_text)
    parser.close()
    if parser.open_blocks:
        raise AuditError("Unclosed <script>/<style> block detected.")
    js_blocks = 0
    for script_match in SCRIPT_TAG_RE.finditer(html_text):
        attrs, body = script_match.group(1), script_match.group(2)
        if JSON_SCRIPT_TYPE_RE.search(attrs):
            continue
        js_blocks += 1
        if js_blocks > MAX_INLINE_JS_SCRIPTS or not body.lstrip().startswith('"use strict";'):
            raise AuditError("Unauthorized or non-strict inline <script> block detected.")


def _check_chapters_quality(doc: AtlasDocument) -> None:
    if not doc.cues:
        return
    named = sum(
        1
        for ch in doc.chapters
        if (title := ch.title.strip()) and not GENERIC_CHAPTER_RE.match(title)
    )
    if named / len(doc.chapters) < MIN_NAMED_CHAPTER_RATIO:
        raise AuditError(
            f"Meaningfully named chapters ratio below 50% ({named}/{len(doc.chapters)})."
        )


def audit_html(html_text: str) -> AtlasDocument:
    """Run all 5 clip-atlas audit quality gates; raise AuditError on failure."""
    size_bytes = len(html_text.encode("utf-8"))
    if size_bytes > MAX_HTML_BYTES:
        raise AuditError(f"Generated HTML exceeds 2.5 MB limit ({size_bytes} > {MAX_HTML_BYTES}).")
    if not html_text.lstrip().lower().startswith("<!doctype html>"):
        raise AuditError("Generated HTML is missing <!DOCTYPE html> declaration.")

    doc = _check_embedded_json(html_text)
    _check_user_notes_json(html_text)
    _check_markup_xss(html_text)
    _check_chapters_quality(doc)

    html_without_data = ATLAS_DATA_RE.sub(
        '<script id="atlas-data" type="application/json">{}</script>', html_text
    )
    for pattern, label in EXTERNAL_REF_PATTERNS:
        if pattern.search(html_without_data):
            raise AuditError(f"External dependency forbidden in single-file HTML: {label}")

    text_without_blobs = WEBP_DATA_URI_RE.sub("data:image/webp;base64,BLOB", html_text)
    for pattern, label in LOCAL_PATH_PATTERNS:
        if pattern.search(text_without_blobs):
            raise AuditError(f"Local machine absolute path leak detected: {label}")

    logger.info("Audit passed: %d bytes, doc_id=%s", size_bytes, doc.doc_id)
    return doc


@functools.lru_cache(maxsize=1)
def _load_render_assets() -> tuple[Template, dict[str, str]]:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    template = env.get_template("base.html")
    js_dir = TEMPLATES_DIR / "js"
    static_ctx = {
        "style_css": (TEMPLATES_DIR / "style.css").read_text(encoding="utf-8"),
        "js_fingerprint": (js_dir / "fingerprint.js").read_text(encoding="utf-8"),
        "js_search": (js_dir / "search.js").read_text(encoding="utf-8"),
        "js_player": (js_dir / "player.js").read_text(encoding="utf-8"),
        "js_notes": (js_dir / "notes.js").read_text(encoding="utf-8"),
        "js_views": (js_dir / "views.js").read_text(encoding="utf-8"),
    }
    return template, static_ctx


def render_html(doc: AtlasDocument, output_path: Path | None = None) -> str:
    """Render AtlasDocument into a zero-XSS single-file HTML and audit it."""
    template, static_ctx = _load_render_assets()
    raw_json = doc.model_dump_json()
    safe_json = escape_json_for_html(raw_json)

    html = template.render(
        title=doc.title,
        atlas_json=safe_json,
        **static_ctx,
    )
    audit_html(html)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html, encoding="utf-8")
    return html
