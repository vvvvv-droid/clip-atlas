from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from clip_atlas.errors import AuditError
from clip_atlas.schema import AtlasDocument

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
MAX_HTML_BYTES = 2_500_000
MIN_NAMED_CHAPTER_RATIO = 0.5
ATLAS_DATA_RE = re.compile(
    r'<script\s+id="atlas-data"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
EXTERNAL_REF_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'<script[^>]+src=["\']https?://', re.IGNORECASE), "External <script src>"),
    (
        re.compile(r'<link[^>]+rel=["\']stylesheet["\'][^>]+href=["\']https?://', re.IGNORECASE),
        "External stylesheet <link>",
    ),
    (re.compile(r'@import\s+url\(["\']?https?://', re.IGNORECASE), "External CSS @import"),
)
LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"[A-Za-z]:\\(?:Users|Documents|Windows|Program Files)", re.IGNORECASE),
        "Win path",
    ),
    (re.compile(r"[A-Za-z]:\\\\(?:Users|Documents|Windows)", re.IGNORECASE), "Escaped Win path"),
    (re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$-]+"), "UNC path"),
    (re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9_.-]+/"), "POSIX home path"),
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
    match = ATLAS_DATA_RE.search(html_text)
    if not match:
        raise AuditError("Missing <script id='atlas-data'> JSON block in generated HTML.")
    raw_json = match.group(1)
    if "</script" in raw_json.lower():
        raise AuditError("Unescaped </script> tag found inside atlas-data JSON block.")
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise AuditError(f"Invalid atlas-data JSON: {exc}") from exc
    return AtlasDocument.model_validate(parsed)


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

    for pattern, label in EXTERNAL_REF_PATTERNS:
        if pattern.search(html_text):
            raise AuditError(f"External dependency forbidden in single-file HTML: {label}")

    for pattern, label in LOCAL_PATH_PATTERNS:
        if pattern.search(html_text):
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
