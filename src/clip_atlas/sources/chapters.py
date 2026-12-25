from __future__ import annotations

import math

from clip_atlas import schema
from clip_atlas.schema import RawChapter


def seconds_to_ms(value: object) -> int | None:
    """Convert a non-negative finite seconds value (number or numeric string) to ms."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    scaled = seconds * 1000
    if not math.isfinite(scaled) or scaled > schema.MAX_DURATION_MS:
        return None
    return round(scaled)


def build_raw_chapters(
    items: list[tuple[str, int, int | None]], duration_ms: int
) -> list[RawChapter]:
    """Resolve open-ended (start, end|None) chapter tuples into ordered RawChapters."""
    ordered = sorted(items, key=lambda item: item[1])
    chapters: list[RawChapter] = []
    for idx, (title, start_ms, end_ms) in enumerate(ordered):
        next_start = ordered[idx + 1][1] if idx + 1 < len(ordered) else None
        fallback = next_start if next_start is not None else duration_ms
        resolved_end = end_ms if end_ms is not None else fallback
        label = title.strip() or f"Chapter {idx + 1}"
        chapters.append(
            RawChapter(title=label, start_ms=start_ms, end_ms=max(start_ms, resolved_end))
        )
    return chapters


def chapters_from_dicts(raw: object, keys: tuple[str, str], duration_ms: int) -> list[RawChapter]:
    """Parse [{<start_key>, <end_key>, title, toc}] chapter dicts (yt-dlp / Podcasting 2.0)."""
    if not isinstance(raw, list):
        return []
    start_key, end_key = keys
    items: list[tuple[str, int, int | None]] = []
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("toc") is False:
            continue
        start_ms = seconds_to_ms(entry.get(start_key))
        if start_ms is None:
            continue
        title = entry.get("title")
        label = title if isinstance(title, str) else ""
        items.append((label, start_ms, seconds_to_ms(entry.get(end_key))))
    return build_raw_chapters(items, duration_ms)
