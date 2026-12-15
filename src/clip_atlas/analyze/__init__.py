from __future__ import annotations

import json
import logging
from pathlib import Path

from clip_atlas.analyze.keyframes import (
    MAX_HTML_BYTES_DEFAULT,
    allocate_keyframe_budget,
    compute_dynamic_frame_budget,
    detect_ffmpeg_fps_mode,
    extract_keyframes,
)
from clip_atlas.analyze.segmenter import segment_chapters
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Keyframe,
    ParsedMedia,
    SourceKind,
    compute_doc_id,
)

logger = logging.getLogger(__name__)
TEMPLATE_OVERHEAD_ESTIMATE = 65_000


def _attach_chapter_keyframes(chapters: list[Chapter], keyframes: list[Keyframe]) -> list[Chapter]:
    if not keyframes:
        return chapters
    first_for_chapter: dict[int, int] = {}
    for kf in keyframes:
        if kf.chapter_id not in first_for_chapter:
            first_for_chapter[kf.chapter_id] = kf.id
    return [ch.model_copy(update={"keyframe_id": first_for_chapter.get(ch.id)}) for ch in chapters]


def analyze_media(
    parsed: ParsedMedia,
    ffmpeg_bin: str = "ffmpeg",
    max_html_bytes: int = MAX_HTML_BYTES_DEFAULT,
) -> AtlasDocument:
    """Stage 3: segment chapters, extract budgeted keyframes, build AtlasDocument."""
    chapters, updated_cues = segment_chapters(parsed)
    bundle = parsed.bundle
    media_filename = Path(bundle.media_path).name if bundle.media_path else None
    cue_json_overhead = len(
        json.dumps([c.model_dump() for c in updated_cues], ensure_ascii=False).encode("utf-8")
    )
    budget_bytes = compute_dynamic_frame_budget(
        text_overhead_bytes=cue_json_overhead + TEMPLATE_OVERHEAD_ESTIMATE,
        max_total_html_bytes=max_html_bytes,
    )

    keyframes: list[Keyframe] = []
    is_video = bundle.source_kind == SourceKind.LOCAL_VIDEO and bundle.media_path is not None
    if is_video and bundle.media_path is not None:
        keyframes = extract_keyframes(
            media_path=Path(bundle.media_path),
            chapters=chapters,
            duration_ms=bundle.duration_ms,
            budget_bytes=budget_bytes,
            ffmpeg_bin=ffmpeg_bin,
        )

    linked_chapters = _attach_chapter_keyframes(chapters, keyframes)
    doc_id = compute_doc_id(
        source_kind=bundle.source_kind,
        duration_ms=bundle.duration_ms,
        fingerprint_hex=bundle.fingerprint.edge_fnv1a_hex,
        source_url=bundle.source_url,
        first_cues=[c.text_primary for c in updated_cues[:3]],
    )
    logger.info(
        "Analyzed doc_id=%s chapters=%d cues=%d keyframes=%d",
        doc_id,
        len(linked_chapters),
        len(updated_cues),
        len(keyframes),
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
        chapters=linked_chapters,
        cues=updated_cues,
        keyframes=keyframes,
    )


__all__ = [
    "allocate_keyframe_budget",
    "analyze_media",
    "compute_dynamic_frame_budget",
    "detect_ffmpeg_fps_mode",
    "extract_keyframes",
    "segment_chapters",
]
