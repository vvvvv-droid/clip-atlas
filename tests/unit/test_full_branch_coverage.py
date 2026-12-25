from __future__ import annotations

import io
from unittest.mock import patch

from PIL import Image
from typer.testing import CliRunner

from clip_atlas.analyze import _attach_chapter_keyframes
from clip_atlas.analyze.budget import (
    KEYFRAME_META_OVERHEAD_BYTES,
    RawFrame,
    _encode_lowest_tier_smart,
    _thin_anchor_pool,
    allocate_keyframe_budget,
    select_within_cap,
)
from clip_atlas.analyze.keyframes import _chapter_span_distance
from clip_atlas.analyze.segmenter import (
    _cosine_similarity,
    _precompute_texttiling_valleys,
    _tokenize_text,
)
from clip_atlas.cli import app
from clip_atlas.errors import ExternalToolError
from clip_atlas.ingest.media import _extract_chapters, _try_pair_dual_tracks
from clip_atlas.ingest.subtitles import _dedupe_rolling_entries, _join_fragments, _RawEntry
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, Keyframe, SourceKind
from clip_atlas.sources.local import _matches_media_stem


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(20, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_analyze_and_budget_remaining_branches() -> None:
    chapters = [Chapter(id=0, title="Intro", start_ms=0, end_ms=5000, cue_ids=[0])]
    kfs = [
        Keyframe(id=0, timestamp_ms=500, webp_base64="data:image/webp;base64,AA==", chapter_id=0),
        Keyframe(id=1, timestamp_ms=1500, webp_base64="data:image/webp;base64,AA==", chapter_id=0),
    ]
    attached = _attach_chapter_keyframes(chapters, kfs)
    assert attached[0].keyframe_id == 0

    assert _chapter_span_distance(2500, chapters[0]) == 0
    assert _thin_anchor_pool([], 100) == []
    assert allocate_keyframe_budget([], 0) == []

    img_bytes = _tiny_png_bytes()
    many = [
        RawFrame(timestamp_ms=i * 100, chapter_id=i % 2, image_bytes=img_bytes, phash="0" * 16)
        for i in range(130)
    ]
    selected = select_within_cap(many)
    assert len(selected) == 120

    two_frames = [
        RawFrame(timestamp_ms=0, chapter_id=0, image_bytes=img_bytes, phash="0" * 16),
        RawFrame(timestamp_ms=1000, chapter_id=0, image_bytes=img_bytes, phash="f" * 16),
    ]
    tight = _encode_lowest_tier_smart(
        two_frames, [None, None], budget_bytes=KEYFRAME_META_OVERHEAD_BYTES + 120
    )
    assert len(tight) == 1


def test_segmenter_cli_and_schema_remaining_branches() -> None:
    sim = _cosine_similarity(_tokenize_text("alpha beta"), _tokenize_text("alpha beta gamma"))
    assert 0.5 < sim <= 1.0

    cues = [
        Cue(id=i, start_ms=i * 1000, end_ms=(i + 1) * 1000, text_primary="...", chapter_id=0)
        for i in range(10)
    ]
    valleys = _precompute_texttiling_valleys(cues)
    assert valleys == set()

    mixed_cues = [
        Cue(
            id=i,
            start_ms=i * 1000,
            end_ms=(i + 1) * 1000,
            text_primary="..." if i < 3 else "python compiler lecture",
            chapter_id=0,
        )
        for i in range(6)
    ]
    assert _precompute_texttiling_valleys(mixed_cues) == {3}

    runner = CliRunner()
    with patch("clip_atlas.cli.detect_ffmpeg_fps_mode", side_effect=ExternalToolError("no ffmpeg")):
        res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0
    assert "unavailable" in res.stdout

    empty_doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Empty Atlas",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=0,
        chapters=[],
        cues=[],
        keyframes=[],
    )
    assert audit_html(render_html(empty_doc)).doc_id == empty_doc.doc_id
    assert _matches_media_stem("lecture", "lecture") is True


def test_ingest_media_and_subtitles_remaining_branches() -> None:
    raw_chapters: list[dict[str, object]] = [
        {"start_time": "0.0", "end_time": "5.0", "tags": {"title": 123}},
        {"start_time": "5.0", "end_time": "10.0"},
    ]
    extracted = _extract_chapters(raw_chapters)
    assert [c.title for c in extracted] == ["Chapter 1", "Chapter 2"]

    primary = [
        Cue(id=0, start_ms=1000, end_ms=2000, text_primary="First line", chapter_id=0),
        Cue(id=1, start_ms=1100, end_ms=2100, text_primary="Second line", chapter_id=0),
    ]
    secondary = [
        Cue(id=0, start_ms=1050, end_ms=2050, text_primary="第一行", chapter_id=0),
    ]
    paired = _try_pair_dual_tracks(primary, secondary)
    assert paired is not None
    assert paired[0].text_secondary == "第一行"
    assert paired[1].text_secondary is None

    entries = [
        _RawEntry(start_ms=0, end_ms=1000, lines=[]),
        _RawEntry(start_ms=1000, end_ms=2000, lines=["Same line"]),
        _RawEntry(start_ms=2050, end_ms=2100, lines=[]),
        _RawEntry(start_ms=2150, end_ms=3000, lines=["Same line"]),
    ]
    deduped = _dedupe_rolling_entries(entries)
    assert len(deduped) == 1
    assert deduped[0].end_ms == 3000
    assert _join_fragments("hello", "world") == "hello world"
