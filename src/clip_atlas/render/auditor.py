from __future__ import annotations

import json
import logging
import re
from html.parser import HTMLParser

from pydantic import ValidationError

from clip_atlas.errors import AuditError
from clip_atlas.schema import MAX_HTML_BYTES as MAX_HTML_BYTES
from clip_atlas.schema import AtlasDocument

logger = logging.getLogger(__name__)

MIN_NAMED_CHAPTER_RATIO = 0.5
MAX_CONTROL_CODEPOINT = 0x20
ATLAS_DATA_RE = re.compile(
    r'<script\s+id="atlas-data"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
ATLAS_NOTES_RE = re.compile(
    r'<script\s+id="atlas-user-notes"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
MAX_INLINE_JS_SCRIPTS = 5
ALLOWED_JSON_SCRIPT_IDS = frozenset({"atlas-data", "atlas-user-notes"})
FORBIDDEN_ATTRS = frozenset({"srcdoc", "ping"})
ACTIVE_URI_ATTRS = frozenset(
    {
        "href",
        "src",
        "action",
        "data",
        "xlink:href",
        "formaction",
        "poster",
        "cite",
        "background",
        "manifest",
    }
)
EXTERNAL_SRC_TAGS = frozenset(
    {"script", "iframe", "img", "audio", "video", "source", "embed", "track", "input"}
)
EXTERNAL_HREF_TAGS = frozenset({"link", "base", "use", "image", "feimage", "script"})
EXTERNAL_ALWAYS_ATTRS = frozenset(
    {"action", "data", "formaction", "poster", "background", "manifest", "xlink:href"}
)
ACTIVE_URI_SCHEME_RE = re.compile(
    r"^(?:javascript|vbscript):|"
    r"^data:(?!image/(?:webp|png|jpeg|gif);base64,)",
    re.IGNORECASE,
)
EXTERNAL_URL_RE = re.compile(r"^(?:https?:)?//", re.IGNORECASE)
SRCSET_DESCRIPTOR_RE = re.compile(r"\s+\d+(?:\.\d+)?[wx]\s*$", re.IGNORECASE)
URI_CONTROL_RE = re.compile(r"[\x00-\x20\u00a0]+")
WEBP_DATA_URI_RE = re.compile(r"data:image/webp;base64,[A-Za-z0-9+/=]+")
EXTERNAL_REF_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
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
        re.compile(r"(?<![A-Za-z0-9_:/\\])//[A-Za-z0-9_.-]+/[A-Za-z0-9_$-]+"),
        "POSIX UNC path",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_:/])/(?:Users|home|root|opt|mnt|tmp|var|private|Volumes|etc)/[A-Za-z0-9_.-]+"
        ),
        "POSIX local path",
    ),
    (
        re.compile(r"file://(?:/|[A-Za-z]:|[A-Za-z0-9_.-]+/)", re.IGNORECASE),
        "file:// URI leak",
    ),
)
GENERIC_CHAPTER_RE = re.compile(r"^(?:chapter|section)\s*\d+$", re.IGNORECASE)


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


def _check_source_url(doc: AtlasDocument) -> None:
    url = doc.source_url
    if url is None:
        return
    if any(ord(ch) <= MAX_CONTROL_CODEPOINT for ch in url) or not url.lower().startswith(
        ("http://", "https://")
    ):
        raise AuditError(f"Unsafe or non-http(s) source_url in atlas-data: {url!r}")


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


def _is_external_url_attr(tag: str, name: str) -> bool:
    return (
        name in EXTERNAL_ALWAYS_ATTRS
        or (name == "src" and tag in EXTERNAL_SRC_TAGS)
        or (name == "href" and tag in EXTERNAL_HREF_TAGS)
    )


def _validate_srcset(value: str) -> None:
    safe_val = WEBP_DATA_URI_RE.sub("data:image/webp;base64;BLOB", value)
    for entry in safe_val.split(","):
        candidate = SRCSET_DESCRIPTOR_RE.sub("", entry.strip())
        normalized = (
            URI_CONTROL_RE.sub("", candidate)
            .lower()
            .replace("data:image/webp;base64;blob", "data:image/webp;base64,blob")
        )
        if not normalized:
            continue
        if ACTIVE_URI_SCHEME_RE.match(normalized):
            raise AuditError("Active script/data URI in srcset attribute.")
        if EXTERNAL_URL_RE.match(normalized):
            raise AuditError("External dependency forbidden in single-file HTML: srcset URL")


class _MarkupSafetyParser(HTMLParser):
    """Validate real HTML tags/attributes and strictly audit every <script> block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open_blocks: list[str] = []
        self._script_is_json = False
        self._script_chunks: list[str] = []
        self.js_blocks = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.open_blocks.append(tag)
        if tag == "script":
            self._enter_script(attrs)
        if tag == "meta" and any(
            n == "http-equiv" and v is not None and v.strip().lower() == "refresh" for n, v in attrs
        ):
            raise AuditError("External dependency forbidden in single-file HTML: Meta refresh")
        self._validate_attrs(tag, attrs)

    def _enter_script(self, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {n.lower(): (v or "").strip() for n, v in attrs}
        self._script_is_json = (
            attr_map.get("type", "").lower() == "application/json"
            and "src" not in attr_map
            and attr_map.get("id", "") in ALLOWED_JSON_SCRIPT_IDS
        )
        self._script_chunks = []

    def handle_data(self, data: str) -> None:
        if self.open_blocks and self.open_blocks[-1] == "script":
            self._script_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            if not self.open_blocks or self.open_blocks[-1] != tag:
                raise AuditError(f"Unmatched closing </{tag}> tag detected.")
            self.open_blocks.pop()
            if tag == "script":
                self._finish_script()

    def _finish_script(self) -> None:
        if self._script_is_json:
            self._script_is_json = False
            self._script_chunks = []
            return
        body = "".join(self._script_chunks)
        self._script_chunks = []
        self.js_blocks += 1
        if self.js_blocks > MAX_INLINE_JS_SCRIPTS or not body.lstrip().startswith('"use strict";'):
            raise AuditError("Unauthorized or non-strict inline <script> block detected.")

    def _validate_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name.startswith("on"):
                raise AuditError(f"Inline HTML event handler attribute detected: {name}")
            if name in FORBIDDEN_ATTRS:
                raise AuditError(f"Forbidden HTML attribute detected: {name}")
            if value is None:
                continue
            if name == "srcset":
                _validate_srcset(value)
                continue
            normalized = URI_CONTROL_RE.sub("", value).lower()
            if name in ACTIVE_URI_ATTRS and ACTIVE_URI_SCHEME_RE.match(normalized):
                raise AuditError(
                    "Active script/data URI in HTML attribute after entity normalization."
                )
            if _is_external_url_attr(tag, name) and EXTERNAL_URL_RE.match(normalized):
                raise AuditError(
                    f"External dependency forbidden in single-file HTML: <{tag} {name}>"
                )


def _check_markup_xss(html_text: str) -> None:
    parser = _MarkupSafetyParser()
    parser.feed(html_text)
    parser.close()
    if parser.open_blocks:
        raise AuditError("Unclosed <script>/<style> block detected.")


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
    _check_source_url(doc)
    _check_user_notes_json(html_text)
    _check_markup_xss(html_text)
    _check_chapters_quality(doc)

    html_without_json = ATLAS_DATA_RE.sub(
        '<script id="atlas-data" type="application/json">{}</script>', html_text
    )
    html_without_json = ATLAS_NOTES_RE.sub(
        '<script id="atlas-user-notes" type="application/json">{}</script>', html_without_json
    )
    html_without_json = WEBP_DATA_URI_RE.sub("data:image/webp;base64,BLOB", html_without_json)
    for pattern, label in EXTERNAL_REF_PATTERNS:
        if pattern.search(html_without_json):
            raise AuditError(f"External dependency forbidden in single-file HTML: {label}")

    text_without_blobs = WEBP_DATA_URI_RE.sub("data:image/webp;base64,BLOB", html_text)
    for pattern, label in LOCAL_PATH_PATTERNS:
        if pattern.search(text_without_blobs):
            raise AuditError(f"Local machine absolute path leak detected: {label}")

    logger.info("Audit passed: %d bytes, doc_id=%s", size_bytes, doc.doc_id)
    return doc
