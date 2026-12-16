from __future__ import annotations

from pathlib import Path

import pytest

from clip_atlas.errors import AuditError
from clip_atlas.ingest import parse_subtitle_file
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind


def _clean_doc_html() -> str:
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Nightly Audit Fixture",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Nightly Intro", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[
            Cue(
                id=0,
                start_ms=0,
                end_ms=4000,
                text_primary="Clean transcript",
                chapter_id=0,
            )
        ],
    )
    return render_html(doc)


def test_ass_hard_space_escape_is_cleaned_to_separator(tmp_path: Path) -> None:
    ass = tmp_path / "hard_space.ass"
    ass.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\\hWorld\n",
        encoding="utf-8",
    )
    cues, _ = parse_subtitle_file(ass)
    assert [c.text_primary for c in cues] == ["Hello World"]


def test_audit_html_rejects_unbalanced_script_and_style_blocks() -> None:
    html = _clean_doc_html()
    assert audit_html(html).doc_id == "0123456789abcdef"
    variants = [
        html.replace("</body>", "<script>alert(1)</body>"),
        html.replace("</body>", '<script>"use strict";alert(1)</body>'),
        html.replace("</body>", "<style>body{color:red}</body>"),
        html.replace("</body>", "</script></body>"),
        html.replace(
            '<script id="atlas-data"',
            '<script>"use strict";<script id="atlas-data"',
        ),
    ]
    for mutated in variants:
        with pytest.raises(AuditError):
            audit_html(mutated)


def test_audit_html_rejects_obfuscated_active_uri_and_quoted_event_attrs() -> None:
    html = _clean_doc_html()
    bad_fragments = [
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<a href="javascript&colon;alert(1)">x</a>',
        '<a href="&#x6a;avascript&#x3a;alert(1)">x</a>',
        '<a href="java\tscript:alert(1)">x</a>',
        '<img src="&#100;ata:text/html,<b>x</b>">',
        '<div title="x>y" onclick="alert(1)">x</div>',
        "<div title='x>y' onmouseover='alert(1)'>x</div>",
        '<svg><a xlink:href="javascript:alert(1)">x</a></svg>',
        '<form action="javascript:alert(1)"><button>x</button></form>',
    ]
    for fragment in bad_fragments:
        with pytest.raises(AuditError):
            audit_html(html.replace("</body>", fragment + "</body>"))
    safe_fragments = [
        '<a href="https://example.com/?a=1&amp;b=2">ok</a>',
        '<a href="docs/readme.html">ok</a>',
        '<img src="data:image/png;base64,AAAA">',
    ]
    for fragment in safe_fragments:
        mutated = html.replace("</body>", fragment + "</body>")
        assert audit_html(mutated).doc_id == "0123456789abcdef"
