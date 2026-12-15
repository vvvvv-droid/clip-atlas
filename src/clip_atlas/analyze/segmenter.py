from __future__ import annotations

import logging
import math
import re
from collections import Counter

from clip_atlas.schema import Chapter, Cue, ParsedMedia

logger = logging.getLogger(__name__)

PAUSE_THRESHOLD_MS = 2500
SCENE_SNAP_WINDOW_MS = 2000
TEXTTILING_WINDOW = 3
COSINE_VALLEY_THRESHOLD = 0.15
MIN_CHAPTER_CUES = 2
WORD_RE = re.compile(r"[a-z0-9]{2,}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _tokenize_text(text: str) -> Counter[str]:
    lower = text.lower()
    tokens: list[str] = WORD_RE.findall(lower)
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return Counter(tokens)


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _derive_chapter_title(cues: list[Cue], fallback_idx: int) -> str:
    if not cues:
        return f"Section {fallback_idx + 1}"
    text = cues[0].text_primary.strip()
    if not text:
        return f"Section {fallback_idx + 1}"
    snippet = text[:42].rstrip(" ,.;:!?\uff0c\u3002\uff1b\uff1a\uff1f\uff01")
    return snippet if snippet else f"Section {fallback_idx + 1}"


def _derive_summary(cues: list[Cue]) -> str:
    joined = " ".join(c.text_primary.strip() for c in cues[:3] if c.text_primary.strip())
    return joined[:140]


def _segment_from_embedded(parsed: ParsedMedia) -> tuple[list[Chapter], list[Cue]]:
    chapters: list[Chapter] = []
    raw_chapters = parsed.bundle.embedded_chapters
    assigned_cues: list[Cue] = []
    buckets: dict[int, list[int]] = {i: [] for i in range(len(raw_chapters))}

    for cue in parsed.cues:
        chosen = 0
        for idx, raw in enumerate(raw_chapters):
            if raw.start_ms <= cue.start_ms <= raw.end_ms or cue.start_ms >= raw.start_ms:
                chosen = idx
        buckets[chosen].append(cue.id)
        assigned_cues.append(cue.model_copy(update={"chapter_id": chosen}))

    cue_map = {c.id: c for c in assigned_cues}
    for idx, raw in enumerate(raw_chapters):
        cids = buckets[idx]
        ch_cues = [cue_map[cid] for cid in cids]
        chapters.append(
            Chapter(
                id=idx,
                title=raw.title.strip() or _derive_chapter_title(ch_cues, idx),
                start_ms=raw.start_ms,
                end_ms=raw.end_ms,
                summary=_derive_summary(ch_cues),
                cue_ids=cids,
            )
        )
    return chapters, assigned_cues


def _is_texttiling_valley(cues: list[Cue], idx: int) -> bool:
    if idx < TEXTTILING_WINDOW or idx + TEXTTILING_WINDOW > len(cues):
        return False
    left = Counter[str]()
    right = Counter[str]()
    for c in cues[idx - TEXTTILING_WINDOW : idx]:
        left.update(_tokenize_text(c.text_primary))
    for c in cues[idx : idx + TEXTTILING_WINDOW]:
        right.update(_tokenize_text(c.text_primary))
    return _cosine_similarity(left, right) < COSINE_VALLEY_THRESHOLD


def _find_split_indices(cues: list[Cue], scene_timestamps_ms: list[int]) -> list[int]:
    splits: list[int] = [0]
    for idx in range(1, len(cues)):
        prev_end = cues[idx - 1].end_ms
        curr_start = cues[idx].start_ms
        long_pause = (curr_start - prev_end) > PAUSE_THRESHOLD_MS
        near_scene = any(abs(ts - curr_start) <= SCENE_SNAP_WINDOW_MS for ts in scene_timestamps_ms)
        enough_cues = (idx - splits[-1]) >= MIN_CHAPTER_CUES
        valley = enough_cues and _is_texttiling_valley(cues, idx)
        if long_pause or (near_scene and enough_cues) or valley:
            splits.append(idx)
    return splits


def segment_chapters(
    parsed: ParsedMedia,
    scene_timestamps_ms: list[int] | None = None,
) -> tuple[list[Chapter], list[Cue]]:
    """L0 embedded chapters first; otherwise L1 pause + scene + TextTiling segmentation."""
    if parsed.bundle.embedded_chapters:
        return _segment_from_embedded(parsed)

    cues = parsed.cues
    if not cues:
        duration = parsed.bundle.duration_ms
        chapter = Chapter(
            id=0,
            title=parsed.bundle.title or "Overview",
            start_ms=0,
            end_ms=duration,
            summary="",
            cue_ids=[],
        )
        return [chapter], []

    splits = _find_split_indices(cues, scene_timestamps_ms or [])
    chapters: list[Chapter] = []
    updated_cues: list[Cue] = []
    for ch_id, start_idx in enumerate(splits):
        end_idx = splits[ch_id + 1] if ch_id + 1 < len(splits) else len(cues)
        chunk = cues[start_idx:end_idx]
        cids: list[int] = []
        for cue in chunk:
            updated_cues.append(cue.model_copy(update={"chapter_id": ch_id}))
            cids.append(cue.id)
        chapters.append(
            Chapter(
                id=ch_id,
                title=_derive_chapter_title(chunk, ch_id),
                start_ms=chunk[0].start_ms,
                end_ms=chunk[-1].end_ms,
                summary=_derive_summary(chunk),
                cue_ids=cids,
            )
        )
    logger.info("Segmented %d cues into %d chapters", len(updated_cues), len(chapters))
    return chapters, updated_cues
