from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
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
            r"(?<![A-Za-z0-9_:/])/(?:Users|home|root|opt|mnt|tmp|var|private|Volumes|etc)/[A-Za-z0-9_.-]+/"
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


def _check_chapters_quality(doc: AtlasDocument) -> None:
    if not doc.cues:
        return
    if not doc.chapters:
        raise AuditError("Non-empty transcript must contain at least 1 chapter.")
    named = sum(
        1 for ch in doc.chapters if ch.title.strip() and not GENERIC_CHAPTER_RE.match(ch.title)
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


def render_html(doc: AtlasDocument, output_path: Path | None = None) -> str:
    """Render AtlasDocument into a zero-XSS single-file HTML and audit it."""
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    template = env.get_template("base.html")

    js_dir = TEMPLATES_DIR / "js"
    raw_json = doc.model_dump_json()
    safe_json = escape_json_for_html(raw_json)

    html = template.render(
        title=doc.title,
        style_css=(TEMPLATES_DIR / "style.css").read_text(encoding="utf-8"),
        atlas_json=safe_json,
        js_fingerprint=(js_dir / "fingerprint.js").read_text(encoding="utf-8"),
        js_search=(js_dir / "search.js").read_text(encoding="utf-8"),
        js_player=(js_dir / "player.js").read_text(encoding="utf-8"),
        js_notes=(js_dir / "notes.js").read_text(encoding="utf-8"),
        js_views=(js_dir / "views.js").read_text(encoding="utf-8"),
    )
    audit_html(html)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html, encoding="utf-8")
    return html
