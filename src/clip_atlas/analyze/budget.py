from __future__ import annotations

import base64
import io
from dataclasses import dataclass

from PIL import Image

from clip_atlas.schema import MAX_HTML_BYTES, Keyframe

MAX_KEYFRAMES = 120
MAX_DECODE_WIDTH = 480
MAX_FRAME_BUDGET_CAP = 1_800_000
SAFETY_MARGIN_BYTES = 100_000
MAX_HTML_BYTES_DEFAULT = MAX_HTML_BYTES
KEYFRAME_META_OVERHEAD_BYTES = 160
WEBP_METHOD_FAST = 2
QUALITY_TIERS: tuple[tuple[int, int], ...] = (
    (480, 62),
    (480, 48),
    (360, 42),
    (240, 35),
)


@dataclass(frozen=True)
class RawFrame:
    timestamp_ms: int
    chapter_id: int
    image_bytes: bytes
    phash: str
    score: float = 1.0


def _decode_rgb_base(raw_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb: Image.Image = img.convert("RGB")
        if rgb.width > MAX_DECODE_WIDTH:
            ratio = MAX_DECODE_WIDTH / float(rgb.width)
            new_h = max(1, round(rgb.height * ratio))
            resized: Image.Image = rgb.resize((MAX_DECODE_WIDTH, new_h), Image.Resampling.LANCZOS)
            return resized
        return rgb


def _encode_pil_webp_uri(rgb: Image.Image, width: int, quality: int) -> str:
    target: Image.Image = rgb
    if rgb.width > width:
        ratio = width / float(rgb.width)
        new_h = max(1, round(rgb.height * ratio))
        target = rgb.resize((width, new_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    target.save(buf, format="WEBP", quality=quality, method=WEBP_METHOD_FAST)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/webp;base64,{encoded}"


def compute_dynamic_frame_budget(
    text_overhead_bytes: int,
    max_total_html_bytes: int = MAX_HTML_BYTES_DEFAULT,
) -> int:
    """Dynamic remaining budget: guarantees single-file HTML never exceeds 2.5 MB."""
    remaining = max(0, max_total_html_bytes - text_overhead_bytes - SAFETY_MARGIN_BYTES)
    return min(MAX_FRAME_BUDGET_CAP, remaining)


def uniform_sample_indices(total: int, keep: int) -> list[int]:
    if total <= 0 or keep <= 0:
        return []
    if keep >= total:
        return list(range(total))
    if keep == 1:
        return [0]
    return sorted({round(i * (total - 1) / (keep - 1)) for i in range(keep)})


def select_within_cap(frames: list[RawFrame]) -> list[RawFrame]:
    if len(frames) <= MAX_KEYFRAMES:
        return sorted(frames, key=lambda f: f.timestamp_ms)
    first_by_chapter: dict[int, RawFrame] = {}
    rest: list[RawFrame] = []
    for frame in frames:
        if frame.chapter_id not in first_by_chapter:
            first_by_chapter[frame.chapter_id] = frame
        else:
            rest.append(frame)
    ordered_anchors = sorted(first_by_chapter.values(), key=lambda f: f.timestamp_ms)
    picks = uniform_sample_indices(len(ordered_anchors), MAX_KEYFRAMES)
    chapter_anchors = [ordered_anchors[i] for i in picks]
    rest.sort(key=lambda f: f.score, reverse=True)
    budget = max(0, MAX_KEYFRAMES - len(chapter_anchors))
    selected = [*chapter_anchors, *rest[:budget]]
    selected.sort(key=lambda f: f.timestamp_ms)
    return selected


def _item_wire_bytes(uri: str) -> int:
    return len(uri.encode("ascii")) + KEYFRAME_META_OVERHEAD_BYTES


def _estimate_encoded_bytes(encoded: list[tuple[RawFrame, str]]) -> int:
    return sum(_item_wire_bytes(uri) for _, uri in encoded)


def _partition_anchors_and_extras(frames: list[RawFrame]) -> tuple[list[int], list[int]]:
    seen_chapters: set[int] = set()
    anchor_idxs: list[int] = []
    extra_idxs: list[int] = []
    for idx, frame in enumerate(frames):
        if frame.chapter_id not in seen_chapters:
            seen_chapters.add(frame.chapter_id)
            anchor_idxs.append(idx)
        else:
            extra_idxs.append(idx)
    return anchor_idxs, extra_idxs


def _thin_anchor_pool(
    pool: list[tuple[RawFrame, str]], budget_bytes: int
) -> list[tuple[RawFrame, str]]:
    original = pool
    while pool:
        total = _estimate_encoded_bytes(pool)
        if total <= budget_bytes:
            return pool
        if len(pool) == 1:
            smallest = min(original, key=lambda pair: _item_wire_bytes(pair[1]))
            return [smallest] if _item_wire_bytes(smallest[1]) <= budget_bytes else []
        est_keep = int(budget_bytes * len(pool) / total)
        keep_n = min(len(pool) - 1, max(1, est_keep))
        pool = [pool[i] for i in uniform_sample_indices(len(pool), keep_n)]
    return []


def _encode_lowest_tier_smart(
    candidates: list[RawFrame],
    decoded: list[Image.Image | None],
    budget_bytes: int,
) -> list[tuple[RawFrame, str]]:
    width, quality = QUALITY_TIERS[-1]
    anchor_idxs, extra_idxs = _partition_anchors_and_extras(candidates)
    anchors: list[tuple[RawFrame, str]] = []
    anchor_bytes = 0
    for idx in anchor_idxs:
        rgb = decoded[idx]
        if rgb is None:
            rgb = _decode_rgb_base(candidates[idx].image_bytes)
            decoded[idx] = rgb
        uri = _encode_pil_webp_uri(rgb, width, quality)
        anchors.append((candidates[idx], uri))
        anchor_bytes += _item_wire_bytes(uri)

    if anchor_bytes > budget_bytes:
        return _thin_anchor_pool(anchors, budget_bytes)

    kept_extras: list[tuple[RawFrame, str]] = []
    used = anchor_bytes
    ranked_extras = sorted(extra_idxs, key=lambda idx: candidates[idx].score, reverse=True)
    for idx in ranked_extras:
        if budget_bytes - used <= KEYFRAME_META_OVERHEAD_BYTES:
            break
        rgb = decoded[idx]
        if rgb is None:
            rgb = _decode_rgb_base(candidates[idx].image_bytes)
            decoded[idx] = rgb
        uri = _encode_pil_webp_uri(rgb, width, quality)
        cost = _item_wire_bytes(uri)
        if used + cost <= budget_bytes:
            kept_extras.append((candidates[idx], uri))
            used += cost
    merged = [*anchors, *kept_extras]
    merged.sort(key=lambda pair: pair[0].timestamp_ms)
    return merged


def allocate_keyframe_budget(frames: list[RawFrame], budget_bytes: int) -> list[Keyframe]:
    """Deterministically encode & downshift WebP keyframes with lazy RGB cache & early abort."""
    if not frames or budget_bytes <= 0:
        return []
    candidates = select_within_cap(frames)
    decoded: list[Image.Image | None] = [None] * len(candidates)

    for width, quality in QUALITY_TIERS[:-1]:
        current: list[tuple[RawFrame, str]] = []
        running_bytes = 0
        exceeded = False
        for idx, frame in enumerate(candidates):
            rgb = decoded[idx]
            if rgb is None:
                rgb = _decode_rgb_base(frame.image_bytes)
                decoded[idx] = rgb
            uri = _encode_pil_webp_uri(rgb, width, quality)
            running_bytes += _item_wire_bytes(uri)
            current.append((frame, uri))
            if running_bytes > budget_bytes:
                exceeded = True
                break
        if not exceeded:
            return [
                Keyframe(
                    id=i,
                    timestamp_ms=f.timestamp_ms,
                    chapter_id=f.chapter_id,
                    webp_base64=u,
                    phash=f.phash,
                )
                for i, (f, u) in enumerate(current)
            ]

    final_encoded = _encode_lowest_tier_smart(candidates, decoded, budget_bytes)
    return [
        Keyframe(
            id=i,
            timestamp_ms=frame.timestamp_ms,
            chapter_id=frame.chapter_id,
            webp_base64=uri,
            phash=frame.phash,
        )
        for i, (frame, uri) in enumerate(final_encoded)
    ]
