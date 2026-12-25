from __future__ import annotations

import functools
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, Template

from clip_atlas.fs_safety import validate_safe_output_path
from clip_atlas.render.auditor import MAX_HTML_BYTES as MAX_HTML_BYTES
from clip_atlas.render.auditor import _MarkupSafetyParser as _MarkupSafetyParser
from clip_atlas.render.auditor import audit_html as audit_html
from clip_atlas.schema import AtlasDocument

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def escape_json_for_html(payload_json: str) -> str:
    """Safely escape JSON for embedding inside an HTML <script> block."""
    return (
        payload_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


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
        validate_safe_output_path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html, encoding="utf-8", newline="\n")
    return html
