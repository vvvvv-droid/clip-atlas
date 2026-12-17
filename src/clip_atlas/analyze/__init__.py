from __future__ import annotations

import logging
from pathlib import Path

from clip_atlas.analyze.budget import (
    MAX_HTML_BYTES_DEFAULT,
    RawFrame,
    allocate_keyframe_budget,
    compute_dynamic_frame_budget,
)
from clip_atlas.analyze.keyframes import (
    detect_ffmpeg_fps_mode,
    extract_keyframes,
    extract_scene_frames,
    finalize_keyframes,
)
from clip_atlas.analyze.segmenter import segment_chapters
from clip_atlas.schema import (
    HTML_JSON_ESCAPE_CHARS,
    AtlasDocument,
    Chapter,
    Cue,
    Keyframe,
    ParsedMedia,
    SourceKind,
    compute_doc_id,
)

logger = logging.getLogger(__name__)
TEMPLATE_OVERHEAD_ESTIMATE = 75_000


def _escaped_json_utf8_len(raw_json: str) -> int:
    extra_bytes = sum(raw_json.count(ch) * 5 for ch in HTML_JSON_ESCAPE_CHARS)
    return len(raw_json.encode("utf-8")) + extra_bytes


def _attach_chapter_keyframes(chapters: list[Chapter], keyframes: list[Keyframe]) -> list[Chapter]:
    if not keyframes:
        return chapters
    first_for_chapter: dict[int, int] = {}
    for kf in keyframes:
        if kf.chapter_id not in first_for_chapter:
            first_for_chapter[kf.chapter_id] = kf.id
    return [ch.model_copy(update={"keyframe_id": first_for_chapter.get(ch.id)}) for ch in chapters]


def _build_skeleton_document(
    parsed: ParsedMedia,
    chapters: list[Chapter],
    updated_cues: list[Cue],
) -> AtlasDocument:
    bundle = parsed.bundle
    media_filename = Path(bundle.media_path).name if bundle.media_path else None
    doc_id = compute_doc_id(
        source_kind=bundle.source_kind,
        duration_ms=bundle.duration_ms,
        fingerprint_hex=bundle.fingerprint.edge_fnv1a_hex,
        source_url=bundle.source_url,
        first_cues=[c.text_primary for c in updated_cues[:3]],
    )
    return AtlasDocument(
        doc_id=doc_id,
        title=bundle.title,
        source_kind=bundle.source_kind,
        duration_ms=bundle.duration_ms,
        fps=bundle.fps,
        media_filename=media_filename,
        source_url=bundle.source_url,
        fingerprint=bundle.fingerprint,
        is_bilingual=parsed.is_bilingual,
        chapters=chapters,
        cues=updated_cues,
        keyframes=[],
    )


def _finalize_document(
    skeleton: AtlasDocument,
    linked_chapters: list[Chapter],
    keyframes: list[Keyframe],
) -> AtlasDocument:
    """Construct validated final AtlasDocument so Pydantic integrity checks always execute."""
    return AtlasDocument(
        schema_version=skeleton.schema_version,
        doc_id=skeleton.doc_id,
        title=skeleton.title,
        source_kind=skeleton.source_kind,
        duration_ms=skeleton.duration_ms,
        fps=skeleton.fps,
        media_filename=skeleton.media_filename,
        source_url=skeleton.source_url,
        fingerprint=skeleton.fingerprint,
        is_bilingual=skeleton.is_bilingual,
        chapters=linked_chapters,
        cues=skeleton.cues,
        keyframes=keyframes,
    )


def analyze_media(
    parsed: ParsedMedia,
    ffmpeg_bin: str = "ffmpeg",
    max_html_bytes: int = MAX_HTML_BYTES_DEFAULT,
) -> AtlasDocument:
    """Stage 3: extract scene cuts once, segment chapters, allocate exact keyframe budget."""
    bundle = parsed.bundle
    is_video = bundle.source_kind == SourceKind.LOCAL_VIDEO and bundle.media_path is not None
    raw_scene_frames: list[RawFrame] = []
    if is_video and bundle.media_path is not None:
        raw_scene_frames = extract_scene_frames(Path(bundle.media_path), ffmpeg_bin=ffmpeg_bin)

    scene_ts = [f.timestamp_ms for f in raw_scene_frames]
    chapters, updated_cues = segment_chapters(parsed, scene_timestamps_ms=scene_ts)
    skeleton = _build_skeleton_document(parsed, chapters, updated_cues)
    exact_doc_bytes = _escaped_json_utf8_len(skeleton.model_dump_json())
    budget_bytes = compute_dynamic_frame_budget(
        text_overhead_bytes=exact_doc_bytes + TEMPLATE_OVERHEAD_ESTIMATE,
        max_total_html_bytes=max_html_bytes,
    )

    keyframes: list[Keyframe] = []
    if is_video and bundle.media_path is not None and budget_bytes > 0:
        deduped = finalize_keyframes(
            raw_scene_frames,
            Path(bundle.media_path),
            chapters,
            bundle.duration_ms,
            ffmpeg_bin=ffmpeg_bin,
        )
        keyframes = allocate_keyframe_budget(deduped, budget_bytes)

    linked_chapters = _attach_chapter_keyframes(chapters, keyframes)
    logger.info(
        "Analyzed doc_id=%s chapters=%d cues=%d keyframes=%d",
        skeleton.doc_id,
        len(linked_chapters),
        len(updated_cues),
        len(keyframes),
    )
    return _finalize_document(skeleton, linked_chapters, keyframes)


__all__ = [
    "allocate_keyframe_budget",
    "analyze_media",
    "compute_dynamic_frame_budget",
    "detect_ffmpeg_fps_mode",
    "extract_keyframes",
    "extract_scene_frames",
    "finalize_keyframes",
    "segment_chapters",
]
