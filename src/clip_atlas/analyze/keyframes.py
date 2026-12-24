from __future__ import annotations

import io
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import imagehash
from PIL import Image

from clip_atlas.analyze.budget import (
    MAX_HTML_BYTES_DEFAULT,
    MAX_KEYFRAMES,
    RawFrame,
    allocate_keyframe_budget,
    compute_dynamic_frame_budget,
    select_within_cap,
    uniform_sample_indices,
)
from clip_atlas.errors import ExternalToolError
from clip_atlas.schema import Chapter, Keyframe

logger = logging.getLogger(__name__)

FFMPEG_TIMEOUT_SEC = 300
PHASH_DUPLICATE_DISTANCE = 6
MIN_SCENE_GAP_MS = 1800
LONG_CHAPTER_MS = 20_000
MIDPOINT_CHAPTER_MS = 30_000
SHOWINFO_PTS_RE = re.compile(r"\[Parsed_showinfo[^\]]*\][^\n]*?\bpts_time:(-?[0-9]+(?:\.[0-9]+)?)")
PTS_TIME_RE = re.compile(r"pts_time:(-?[0-9]+(?:\.[0-9]+)?)")
VERSION_RE = re.compile(r"ffmpeg version\s+n?(\d+)\.(\d+)", re.IGNORECASE)
SCENE_VF = "select='gt(scene,0.22)',showinfo,scale='min(480,iw)':-2"
SINGLE_VF = "scale='min(480,iw)':-2"
_select_within_cap = select_within_cap


def resolve_ffmpeg(ffmpeg_bin: str = "ffmpeg") -> str:
    candidate = Path(ffmpeg_bin)
    if candidate.is_file():
        return str(candidate)
    sibling_dir = str(Path(sys.executable).resolve().parent)
    found = shutil.which(ffmpeg_bin) or shutil.which(ffmpeg_bin, path=sibling_dir)
    if not found:
        raise ExternalToolError(f"Required external binary '{ffmpeg_bin}' was not found on PATH.")
    return found


def detect_ffmpeg_fps_mode(ffmpeg_bin: str = "ffmpeg") -> list[str]:
    """Return ['-fps_mode', 'vfr'] for FFmpeg >= 5.1 (9.0+ safe), else ['-vsync', 'vfr']."""
    exe = resolve_ffmpeg(ffmpeg_bin)
    try:
        proc = subprocess.run(
            [exe, "-version"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ExternalToolError(f"ffmpeg -version failed: {exc}") from exc
    first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
    match = VERSION_RE.search(first_line)
    if match:
        major, minor = int(match.group(1)), int(match.group(2))
        if (major, minor) < (5, 1):
            return ["-vsync", "vfr"]
    return ["-fps_mode", "vfr"]


def _compute_phash(raw_bytes: bytes) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        return str(imagehash.phash(img))


def _dedupe_by_phash(frames: list[RawFrame]) -> list[RawFrame]:
    kept: list[RawFrame] = []
    kept_ints: list[int] = []
    for frame in frames:
        try:
            curr_val = int(frame.phash, 16)
        except ValueError:
            kept.append(frame)
            continue
        if any((curr_val ^ prev).bit_count() <= PHASH_DUPLICATE_DISTANCE for prev in kept_ints):
            continue
        kept.append(frame)
        kept_ints.append(curr_val)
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


def extract_scene_frames(
    media_path: Path,
    chapters: list[Chapter] | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[RawFrame]:
    """Extract scene-change frames scaled <=480px in single FFmpeg pass."""
    exe = resolve_ffmpeg(ffmpeg_bin)
    fps_args = detect_ffmpeg_fps_mode(exe)
    active_chapters = chapters or []
    with tempfile.TemporaryDirectory(prefix="clip_atlas_sc_") as tmp:
        out_pattern = str(Path(tmp) / "frame_%04d.png")
        cmd = [
            exe,
            "-hide_banner",
            "-i",
            str(media_path),
            "-vf",
            SCENE_VF,
            *fps_args,
            "-frames:v",
            str(MAX_KEYFRAMES),
            out_pattern,
        ]
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=FFMPEG_TIMEOUT_SEC,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            msg = f"ffmpeg scene extraction failed: {exc}"
            raise ExternalToolError(msg) from exc

        if proc.returncode != 0:
            raise ExternalToolError(f"ffmpeg failed (exit {proc.returncode}): {proc.stderr[-400:]}")

        raw_matches = SHOWINFO_PTS_RE.findall(proc.stderr) or PTS_TIME_RE.findall(proc.stderr)
        timestamps = [max(0, round(float(m) * 1000)) for m in raw_matches]
        png_files = sorted(Path(tmp).glob("frame_*.png"))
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


def _extract_single_frame(media_path: Path, ts_ms: int, ffmpeg_bin: str) -> bytes | None:
    exe = resolve_ffmpeg(ffmpeg_bin)
    sec = max(0.0, ts_ms / 1000.0)
    with tempfile.TemporaryDirectory(prefix="clip_atlas_fb_") as tmp:
        out_file = Path(tmp) / "shot.png"
        cmd = [
            exe,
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
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ExternalToolError(f"ffmpeg fallback frame capture failed: {exc}") from exc
        if proc.returncode != 0 or not out_file.is_file():
            return None
        return out_file.read_bytes()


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
    anchors = [(ch.start_ms + min(4000, span // 4), ch.id)]
    if span >= MIDPOINT_CHAPTER_MS:
        anchors.append((ch.start_ms + span // 2, ch.id))
    return anchors


def _fallback_uniform_frames(
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    ffmpeg_bin: str,
) -> list[RawFrame]:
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
    unique_times = [unique_times[i] for i in picks]
    frames: list[RawFrame] = []
    for ts_ms, ch_id in unique_times:
        raw_bytes = _extract_single_frame(media_path, ts_ms, ffmpeg_bin)
        if raw_bytes:
            frames.append(
                RawFrame(
                    timestamp_ms=ts_ms,
                    chapter_id=ch_id,
                    image_bytes=raw_bytes,
                    phash=_compute_phash(raw_bytes),
                    score=0.5,
                )
            )
    return frames


def finalize_keyframes(
    scene_frames: list[RawFrame],
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    ffmpeg_bin: str = "ffmpeg",
) -> list[RawFrame]:
    """Rebind pre-extracted scene frames to chapters, dedupe via pHash, and apply fallback."""
    bound_scenes = rebind_frame_chapters(scene_frames, chapters)
    deduped = _thin_temporal_bursts(_dedupe_by_phash(bound_scenes))
    covered = {frame.chapter_id for frame in deduped}
    missing = [ch for ch in chapters if ch.id not in covered]
    if missing or not deduped:
        targets = missing if chapters else []
        fallback = _fallback_uniform_frames(media_path, targets, duration_ms, ffmpeg_bin)
        combined = sorted([*deduped, *fallback], key=lambda f: f.timestamp_ms)
        min_needed = max(1, len(chapters))
        deduped = _dedupe_by_phash(combined) if len(combined) > min_needed else combined
    return sorted(deduped, key=lambda f: f.timestamp_ms)


def extract_keyframes(
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    budget_bytes: int,
    ffmpeg_bin: str = "ffmpeg",
) -> list[Keyframe]:
    """Extract scene + fallback keyframes, deduplicate via pHash, and fit budget."""
    if budget_bytes <= 0:
        return []
    scene_frames = extract_scene_frames(media_path, chapters, ffmpeg_bin)
    deduped = finalize_keyframes(scene_frames, media_path, chapters, duration_ms, ffmpeg_bin)
    return allocate_keyframe_budget(deduped, budget_bytes)


__all__ = [
    "MAX_HTML_BYTES_DEFAULT",
    "MAX_KEYFRAMES",
    "PTS_TIME_RE",
    "RawFrame",
    "allocate_keyframe_budget",
    "compute_dynamic_frame_budget",
    "detect_ffmpeg_fps_mode",
    "extract_keyframes",
    "extract_scene_frames",
    "finalize_keyframes",
]
