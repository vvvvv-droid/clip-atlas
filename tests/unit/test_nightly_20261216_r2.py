from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from clip_atlas.errors import AuditError
from clip_atlas.ingest import parse_subtitle_file, probe_media
from clip_atlas.ingest.media import _extract_chapters, _parse_duration_ms, _parse_fps
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, SourceKind

ROOT = Path(__file__).resolve().parents[2]
NOTES_JS = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js" / "notes.js"


def test_probe_media_rejects_overflowing_ffprobe_numbers() -> None:
    assert _parse_duration_ms("1e308") == 0
    assert _parse_duration_ms(1e308) == 0
    assert _parse_fps("1e308/1e-308") is None
    assert _parse_fps("1e308/1e308") == 1.0

    chapters = _extract_chapters(
        [
            {"start_time": "0.0", "end_time": "1e308"},
            {"start_time": "1e308", "end_time": "1e308"},
            {"start_time": "0.0", "end_time": "2.5", "tags": {"title": "Safe"}},
        ]
    )
    assert [ch.title for ch in chapters] == ["Safe"]
    assert chapters[0].end_ms == 2500

    payload = {
        "format": {"duration": "1e308"},
        "streams": [
            {
                "codec_type": "video",
                "avg_frame_rate": "1e308/1e-308",
                "r_frame_rate": "0/0",
            }
        ],
        "chapters": [{"start_time": "1e308", "end_time": "1e308"}],
    }
    proc = subprocess.CompletedProcess(["ffprobe"], 0, json.dumps(payload), "")
    with (
        patch("clip_atlas.ingest.media._resolve_binary", return_value="ffprobe"),
        patch("clip_atlas.ingest.media.subprocess.run", return_value=proc),
    ):
        result = probe_media(Path("overflow.mp4"))
    assert result.duration_ms == 0
    assert result.fps is None
    assert result.has_video is True
    assert result.chapters == []


def test_cr_only_subtitle_line_endings_are_normalized(tmp_path: Path) -> None:
    cr_srt = tmp_path / "cr_only.srt"
    cr_srt.write_bytes(b"1\r00:00:00,500 --> 00:00:02,000\rHello\rWorld\r")
    cues, is_bilingual = parse_subtitle_file(cr_srt)
    assert is_bilingual is False
    assert len(cues) == 1
    assert cues[0].start_ms == 500
    assert cues[0].end_ms == 2000
    assert cues[0].text_primary == "Hello World"


def test_audit_html_rejects_whitespace_padded_generic_chapter_titles() -> None:
    doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Padding Audit",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=4000, cue_ids=[0])],
        cues=[
            Cue(
                id=0,
                start_ms=0,
                end_ms=4000,
                text_primary="Clean transcript line",
                chapter_id=0,
            )
        ],
    )
    html = render_html(doc)
    assert audit_html(html).doc_id == doc.doc_id
    padded_named = html.replace('"title":"Intro"', '"title":"  Intro  "')
    assert audit_html(padded_named).doc_id == doc.doc_id
    for padded_generic in ("  Chapter 1  ", "\tSection 2\n"):
        mutated = html.replace(
            '"title":"Intro"',
            '"title":' + json.dumps(padded_generic),
        )
        with pytest.raises(AuditError):
            audit_html(mutated)


def test_notes_unstar_all_persists_over_embedded_stars() -> None:
    script = f"""
    const saved = {{}};
    globalThis.window = {{
      localStorage: {{
        getItem: (k) => (k in saved ? saved[k] : null),
        setItem: (k, v) => {{ saved[k] = v; }},
      }},
    }};
    globalThis.document = {{
      getElementById: (id) => id === "atlas-user-notes"
        ? {{ textContent: JSON.stringify({{ stars: [1, 5] }}) }}
        : null,
    }};
    require({json.dumps(str(NOTES_JS))});
    const N = globalThis.window.ClipAtlas.notes;
    const first = N.createNotesStore("0123456789abcdef");
    first.toggleStar(1);
    first.toggleStar(5);
    const afterClear = first.getPayload();
    const second = N.createNotesStore("0123456789abcdef");
    console.log(JSON.stringify({{ afterClear, reloaded: second.getPayload() }}));
    """
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    result = json.loads(proc.stdout.strip())
    assert result["afterClear"] == {"stars": []}
    assert result["reloaded"] == {"stars": []}
