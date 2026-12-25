from __future__ import annotations

import logging
import math
import re
from bisect import bisect_left, bisect_right
from collections import Counter

from clip_atlas.schema import CJK_CHAR_RANGE, Chapter, Cue, ParsedMedia, RawChapter

logger = logging.getLogger(__name__)

PAUSE_THRESHOLD_MS = 2500
SCENE_SNAP_WINDOW_MS = 2000
TEXTTILING_WINDOW = 3
COSINE_VALLEY_THRESHOLD = 0.15
MIN_CHAPTER_CUES = 2
WORD_RE = re.compile(r"[a-z0-9]{2,}")
CJK_RUN_RE = re.compile(f"[{CJK_CHAR_RANGE}]+")
GENERIC_CHAPTER_RE = re.compile(r"^(?:chapter|section)\s*\d+$", re.IGNORECASE)


def _tokenize_text(text: str) -> Counter[str]:
    lower = text.lower()
    tokens: list[str] = WORD_RE.findall(lower)
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return Counter(tokens)


def _cosine_similarity(a: dict[str, int], b: dict[str, int]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b[k] for k, v in a.items() if k in b)
    if dot == 0:
        return 0.0
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b)


def _add_bag_with_norm(acc: dict[str, int], bag: Counter[str], norm_sq: int, sign: int) -> int:
    for tok, delta in bag.items():
        old = acc.get(tok, 0)
        new = old + sign * delta
        norm_sq += new * new - old * old
        if new <= 0:
            acc.pop(tok, None)
        else:
            acc[tok] = new
    return norm_sq


def _precompute_texttiling_valleys(cues: list[Cue]) -> set[int]:
    n = len(cues)
    w = TEXTTILING_WINDOW
    if n < w * 2:
        return set()
    bags = [_tokenize_text(c.text_primary) for c in cues]
    left: dict[str, int] = {}
    right: dict[str, int] = {}
    left_sq = 0
    right_sq = 0
    for i in range(w):
        left_sq = _add_bag_with_norm(left, bags[i], left_sq, 1)
        right_sq = _add_bag_with_norm(right, bags[w + i], right_sq, 1)

    valleys: set[int] = set()
    for idx in range(w, n - w + 1):
        if left_sq > 0 or right_sq > 0:
            if left_sq == 0 or right_sq == 0:
                valleys.add(idx)
            else:
                smaller, larger = (left, right) if len(left) <= len(right) else (right, left)
                dot = sum(v * larger[k] for k, v in smaller.items() if k in larger)
                if dot == 0 or (dot / math.sqrt(left_sq * right_sq)) < COSINE_VALLEY_THRESHOLD:
                    valleys.add(idx)
        if idx < n - w:
            left_sq = _add_bag_with_norm(left, bags[idx - w], left_sq, -1)
            left_sq = _add_bag_with_norm(left, bags[idx], left_sq, 1)
            right_sq = _add_bag_with_norm(right, bags[idx], right_sq, -1)
            right_sq = _add_bag_with_norm(right, bags[idx + w], right_sq, 1)
    return valleys


def _derive_chapter_title(cues: list[Cue], fallback_idx: int) -> str:
    if not cues:
        return f"Section {fallback_idx + 1}"
    text = cues[0].text_primary.strip()
    if not text:
        return f"Section {fallback_idx + 1}"
    snippet = text[:42].rstrip(" ,.;:!?\uff0c\u3002\uff1b\uff1a\uff01\uff1f")
    return snippet if snippet else f"Section {fallback_idx + 1}"


def _derive_summary(cues: list[Cue]) -> str:
    joined = " ".join(c.text_primary.strip() for c in cues[:3] if c.text_primary.strip())
    return joined[:140]


def _in_raw_chapter_span(start_ms: int, idx: int, last_idx: int, raw: RawChapter) -> bool:
    if idx == last_idx:
        return raw.start_ms <= start_ms <= raw.end_ms
    return raw.start_ms <= start_ms < raw.end_ms


def _pick_embedded_chapter(
    start_ms: int,
    ordered_chapters: list[RawChapter],
    chapter_starts: list[int],
) -> int:
    last_idx = len(ordered_chapters) - 1
    pos = bisect_right(chapter_starts, start_ms) - 1
    if pos < 0:
        return 0
    for idx in range(pos, -1, -1):
        if _in_raw_chapter_span(start_ms, idx, last_idx, ordered_chapters[idx]):
            return idx
    return pos


def _segment_from_embedded(parsed: ParsedMedia) -> tuple[list[Chapter], list[Cue]]:
    chapters: list[Chapter] = []
    raw_chapters = sorted(
        parsed.bundle.embedded_chapters,
        key=lambda c: (c.start_ms, c.end_ms),
    )
    chapter_starts = [c.start_ms for c in raw_chapters]
    assigned_cues: list[Cue] = []
    buckets: dict[int, list[int]] = {i: [] for i in range(len(raw_chapters))}

    for cue in parsed.cues:
        chosen = _pick_embedded_chapter(cue.start_ms, raw_chapters, chapter_starts)
        buckets[chosen].append(cue.id)
        assigned_cues.append(cue.model_copy(update={"chapter_id": chosen}))

    cue_map = {c.id: c for c in assigned_cues}
    for idx, raw in enumerate(raw_chapters):
        cids = buckets[idx]
        ch_cues = [cue_map[cid] for cid in cids]
        raw_title = raw.title.strip()
        is_generic = bool(ch_cues) and bool(GENERIC_CHAPTER_RE.match(raw_title))
        title = raw_title if raw_title and not is_generic else _derive_chapter_title(ch_cues, idx)
        chapters.append(
            Chapter(
                id=idx,
                title=title,
                start_ms=raw.start_ms,
                end_ms=raw.end_ms,
                summary=_derive_summary(ch_cues),
                cue_ids=cids,
            )
        )
    return chapters, assigned_cues


def _is_near_scene(ts_ms: int, sorted_scenes: list[int]) -> bool:
    if not sorted_scenes:
        return False
    pos = bisect_left(sorted_scenes, ts_ms)
    if pos < len(sorted_scenes) and (sorted_scenes[pos] - ts_ms) <= SCENE_SNAP_WINDOW_MS:
        return True
    return pos > 0 and (ts_ms - sorted_scenes[pos - 1]) <= SCENE_SNAP_WINDOW_MS


def _find_split_indices(cues: list[Cue], scene_timestamps_ms: list[int]) -> list[int]:
    sorted_scenes = sorted(scene_timestamps_ms)
    valleys = _precompute_texttiling_valleys(cues)
    splits: list[int] = [0]
    for idx in range(1, len(cues)):
        if (idx - splits[-1]) < MIN_CHAPTER_CUES:
            continue
        prev_end = cues[idx - 1].end_ms
        curr_start = cues[idx].start_ms
        long_pause = (curr_start - prev_end) > PAUSE_THRESHOLD_MS
        near_scene = _is_near_scene(curr_start, sorted_scenes)
        valley = idx in valleys
        if long_pause or near_scene or valley:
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
            updated_cues.append(
                cue if cue.chapter_id == ch_id else cue.model_copy(update={"chapter_id": ch_id})
            )
            cids.append(cue.id)
        chapters.append(
            Chapter(
                id=ch_id,
                title=_derive_chapter_title(chunk, ch_id),
                start_ms=chunk[0].start_ms,
                end_ms=max(c.end_ms for c in chunk),
                summary=_derive_summary(chunk),
                cue_ids=cids,
            )
        )
    logger.info("Segmented %d cues into %d chapters", len(updated_cues), len(chapters))
    return chapters, updated_cues
