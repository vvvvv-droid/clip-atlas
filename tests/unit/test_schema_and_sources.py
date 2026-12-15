from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from clip_atlas.errors import InputError
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    Keyframe,
    MediaBundle,
    MediaFingerprint,
    ParsedMedia,
    RawChapter,
    SourceKind,
    compute_doc_id,
)
from clip_atlas.sources import compute_file_fingerprint, load_local_source

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
VALID_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="


def test_atlas_schema_matches_frozen_snapshot() -> None:
    snap_path = FIXTURES / "atlas_schema.snapshot.json"
    expected = json.loads(snap_path.read_text(encoding="utf-8"))
    actual = AtlasDocument.model_json_schema()
    assert actual == expected


def test_schema_time_order_and_monotonic_validators() -> None:
    with pytest.raises(ValidationError):
        RawChapter(title="Bad", start_ms=500, end_ms=100)
    with pytest.raises(ValidationError):
        Cue(id=0, start_ms=200, end_ms=100, text_primary="oops")
    with pytest.raises(ValidationError):
        Chapter(id=0, title="Bad", start_ms=300, end_ms=200)

    bundle = MediaBundle(source_kind=SourceKind.LOCAL_AUDIO, title="T")
    with pytest.raises(ValidationError):
        ParsedMedia(
            bundle=bundle,
            cues=[
                Cue(id=0, start_ms=1000, end_ms=2000, text_primary="a"),
                Cue(id=1, start_ms=500, end_ms=1500, text_primary="b"),
            ],
        )
    with pytest.raises(ValidationError):
        ParsedMedia(
            bundle=bundle,
            cues=[
                Cue(id=0, start_ms=100, end_ms=200, text_primary="a"),
                Cue(id=0, start_ms=300, end_ms=400, text_primary="b"),
            ],
        )


def test_atlas_document_referential_integrity_and_basename_guard() -> None:
    base_kwargs = {
        "doc_id": "0123456789abcdef",
        "title": "Demo",
        "source_kind": SourceKind.LOCAL_VIDEO,
        "duration_ms": 5000,
    }
    with pytest.raises(ValidationError):
        AtlasDocument(**base_kwargs, media_filename="C:/Users/me/video.mp4")

    with pytest.raises(ValidationError):
        AtlasDocument(
            **base_kwargs,
            chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=5000, keyframe_id=99)],
        )

    with pytest.raises(ValidationError):
        AtlasDocument(
            **base_kwargs,
            chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=5000, cue_ids=[42])],
        )

    with pytest.raises(ValidationError):
        AtlasDocument(
            **base_kwargs,
            chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=5000)],
            cues=[Cue(id=0, start_ms=0, end_ms=1000, text_primary="x", chapter_id=9)],
        )

    with pytest.raises(ValidationError):
        AtlasDocument(
            **base_kwargs,
            chapters=[Chapter(id=0, title="Intro", start_ms=0, end_ms=5000)],
            keyframes=[Keyframe(id=0, timestamp_ms=500, chapter_id=7, webp_base64=VALID_WEBP)],
        )

    with pytest.raises(ValidationError):
        AtlasDocument(
            **base_kwargs,
            chapters=[
                Chapter(id=0, title="A", start_ms=0, end_ms=1000),
                Chapter(id=0, title="B", start_ms=1000, end_ms=2000),
            ],
        )


def test_compute_doc_id_stable_across_subtitle_reclean() -> None:
    id1 = compute_doc_id(SourceKind.LOCAL_VIDEO, 15000, "0123456789abcdef", None, ["hello"])
    id2 = compute_doc_id(SourceKind.LOCAL_VIDEO, 15000, "0123456789abcdef", None, ["changed!"])
    assert id1 == id2

    web1 = compute_doc_id(SourceKind.WEB_VIDEO, 1000, "", "https://example.com/v", ["  Hi  there "])
    web2 = compute_doc_id(SourceKind.WEB_VIDEO, 1000, "", "https://example.com/v", ["Hi there"])
    assert web1 == web2


def test_load_local_source_modes_and_errors(tmp_path: Path) -> None:
    bundle_vid = load_local_source(FIXTURES / "sample_15s.mp4", [FIXTURES / "dirty_sample.srt"])
    assert bundle_vid.source_kind == SourceKind.LOCAL_VIDEO
    assert bundle_vid.fingerprint.file_size > 0
    assert len(bundle_vid.fingerprint.edge_fnv1a_hex) == 16

    bundle_aud = load_local_source(FIXTURES / "sample_3s.mp3", [FIXTURES / "dirty_youtube.vtt"])
    assert bundle_aud.source_kind == SourceKind.LOCAL_AUDIO

    bundle_sub = load_local_source(subtitle_paths=[FIXTURES / "dirty_sample.srt"], title="OnlySub")
    assert bundle_sub.media_path is None
    assert bundle_sub.title == "OnlySub"

    # Sibling auto-discovery
    vid_copy = tmp_path / "lecture.mp4"
    sub_copy = tmp_path / "lecture.srt"
    vid_copy.write_bytes((FIXTURES / "sample_15s.mp4").read_bytes())
    sub_copy.write_bytes((FIXTURES / "dirty_sample.srt").read_bytes())
    auto_bundle = load_local_source(vid_copy)
    assert len(auto_bundle.subtitle_paths) == 1
    assert compute_file_fingerprint(vid_copy) == MediaFingerprint(
        file_size=vid_copy.stat().st_size,
        edge_fnv1a_hex=auto_bundle.fingerprint.edge_fnv1a_hex,
    )

    with pytest.raises(InputError):
        load_local_source()
    with pytest.raises(InputError):
        load_local_source(tmp_path / "missing.mp4")
    with pytest.raises(InputError):
        load_local_source(subtitle_paths=[tmp_path / "missing.srt"])
    bad_ext = tmp_path / "notes.txt"
    bad_ext.write_text("hi", encoding="utf-8")
    with pytest.raises(InputError):
        load_local_source(bad_ext)
    with pytest.raises(InputError):
        load_local_source(subtitle_paths=[bad_ext])
