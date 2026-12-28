from __future__ import annotations

import io
import re
from dataclasses import replace
from pathlib import Path

import imagehash
from PIL import Image

from clip_atlas.analyze.budget import MAX_KEYFRAMES, RawFrame, uniform_sample_indices
from clip_atlas.schema import Chapter

PHASH_DUPLICATE_DISTANCE = 6
MIN_SCENE_GAP_MS = 1800
LONG_CHAPTER_MS = 20_000
LONG_CHAPTER_LEAD_IN_MS = 4000
MIDPOINT_CHAPTER_MS = 30_000
SHOWINFO_PTS_RE = re.compile(r"\[Parsed_showinfo[^\]]*\][^\n]*?\bpts_time:(-?[0-9]+(?:\.[0-9]+)?)")
PTS_TIME_RE = re.compile(r"pts_time:(-?[0-9]+(?:\.[0-9]+)?)")
SCENE_VF = "select='gt(scene,0.22)',showinfo,scale='min(480,iw)':-2"
SINGLE_VF = "scale='min(480,iw)':-2"


def _compute_phash(raw_bytes: bytes) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        return str(imagehash.phash(img))


def _dedupe_by_phash(
    frames: list[RawFrame], *, preserve_chapter_anchors: bool = False
) -> list[RawFrame]:
    kept: list[RawFrame] = []
    kept_ints: list[int] = []
    covered_chapters: set[int] = set()
    for frame in frames:
        is_anchor = preserve_chapter_anchors and frame.chapter_id not in covered_chapters
        try:
            curr_val = int(frame.phash, 16)
        except ValueError:
            kept.append(frame)
            covered_chapters.add(frame.chapter_id)
            continue
        if not is_anchor and any(
            (curr_val ^ prev).bit_count() <= PHASH_DUPLICATE_DISTANCE for prev in kept_ints
        ):
            continue
        kept.append(frame)
        kept_ints.append(curr_val)
        covered_chapters.add(frame.chapter_id)
    return kept


def _chapter_span_distance(ts_ms: int, ch: Chapter) -> int:
    if ch.start_ms <= ts_ms <= ch.end_ms:
        return 0
    return min(abs(ts_ms - ch.start_ms), abs(ts_ms - ch.end_ms))


def _assign_chapter_id(timestamp_ms: int, chapters: list[Chapter]) -> int:
    if not chapters:
        return 0
    last_idx = len(chapters) - 1
    for idx, ch in enumerate(chapters):
        if idx == last_idx:
            if ch.start_ms <= timestamp_ms <= ch.end_ms:
                return ch.id
        else:
            upper = min(ch.end_ms + 1, chapters[idx + 1].start_ms)
            if ch.start_ms <= timestamp_ms < upper:
                return ch.id
    closest = min(chapters, key=lambda c: (_chapter_span_distance(timestamp_ms, c), -c.start_ms))
    return closest.id


def rebind_frame_chapters(frames: list[RawFrame], chapters: list[Chapter]) -> list[RawFrame]:
    return [replace(f, chapter_id=_assign_chapter_id(f.timestamp_ms, chapters)) for f in frames]


def _thin_temporal_bursts(frames: list[RawFrame]) -> list[RawFrame]:
    kept: list[RawFrame] = []
    last_by_ch: dict[int, int] = {}
    for frame in sorted(frames, key=lambda f: f.timestamp_ms):
        prev_ts = last_by_ch.get(frame.chapter_id)
        if prev_ts is not None and (frame.timestamp_ms - prev_ts) < MIN_SCENE_GAP_MS:
            continue
        kept.append(frame)
        last_by_ch[frame.chapter_id] = frame.timestamp_ms
    return kept


def _chapter_anchor_timestamps(ch: Chapter) -> list[tuple[int, int]]:
    span = max(0, ch.end_ms - ch.start_ms)
    if span < LONG_CHAPTER_MS:
        return [(ch.start_ms, ch.id)]
    anchors = [(ch.start_ms + LONG_CHAPTER_LEAD_IN_MS, ch.id)]
    if span >= MIDPOINT_CHAPTER_MS:
        anchors.append((ch.start_ms + span // 2, ch.id))
    return anchors


def build_scene_command(
    exe: str, media_path: Path, fps_args: list[str], out_pattern: str
) -> list[str]:
    return [
        exe,
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-i",
        str(media_path),
        "-vf",
        SCENE_VF,
        *fps_args,
        "-frames:v",
        str(MAX_KEYFRAMES),
        out_pattern,
    ]


def build_single_command(exe: str, media_path: Path, sec: float, out_file: Path) -> list[str]:
    return [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{sec:.3f}",
        "-i",
        str(media_path),
        "-vf",
        SINGLE_VF,
        "-frames:v",
        "1",
        str(out_file),
    ]


def collect_scene_frames(
    tmp_dir: Path, stderr: str, active_chapters: list[Chapter]
) -> list[RawFrame]:
    raw_matches = SHOWINFO_PTS_RE.findall(stderr) or PTS_TIME_RE.findall(stderr)
    timestamps = [max(0, round(float(m) * 1000)) for m in raw_matches]
    png_files = sorted(tmp_dir.glob("frame_*.png"))
    frames: list[RawFrame] = []
    for idx, png in enumerate(png_files):
        fallback_ts = frames[-1].timestamp_ms + 1000 if frames else idx * 1000
        ts_ms = timestamps[idx] if idx < len(timestamps) else fallback_ts
        raw_bytes = png.read_bytes()
        frames.append(
            RawFrame(
                timestamp_ms=ts_ms,
                chapter_id=_assign_chapter_id(ts_ms, active_chapters),
                image_bytes=raw_bytes,
                phash=_compute_phash(raw_bytes),
                score=1.0,
            )
        )
    return frames


def build_fallback_targets(chapters: list[Chapter], duration_ms: int) -> list[tuple[int, int]]:
    target_times: list[tuple[int, int]] = []
    if chapters:
        for ch in chapters:
            target_times.extend(_chapter_anchor_timestamps(ch))
    else:
        step = max(1000, duration_ms // 4) if duration_ms > 0 else 1000
        for i in range(4):
            ts = min(max(0, duration_ms - 200), i * step)
            target_times.append((ts, 0))
    unique_times = list(dict.fromkeys(target_times))
    picks = uniform_sample_indices(len(unique_times), MAX_KEYFRAMES)
    return [unique_times[i] for i in picks]
