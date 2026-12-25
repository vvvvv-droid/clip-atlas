from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from clip_atlas.analyze.budget import (
    MAX_HTML_BYTES_DEFAULT,
    MAX_KEYFRAMES,
    RawFrame,
    allocate_keyframe_budget,
    compute_dynamic_frame_budget,
    select_within_cap,
)
from clip_atlas.analyze.frame_ops import (
    PTS_TIME_RE,
    build_fallback_targets,
    build_scene_command,
    build_single_command,
    collect_scene_frames,
    rebind_frame_chapters,
)
from clip_atlas.analyze.frame_ops import _assign_chapter_id as _assign_chapter_id
from clip_atlas.analyze.frame_ops import _chapter_anchor_timestamps as _chapter_anchor_timestamps
from clip_atlas.analyze.frame_ops import _chapter_span_distance as _chapter_span_distance
from clip_atlas.analyze.frame_ops import _compute_phash as _compute_phash
from clip_atlas.analyze.frame_ops import _dedupe_by_phash as _dedupe_by_phash
from clip_atlas.analyze.frame_ops import _thin_temporal_bursts as _thin_temporal_bursts
from clip_atlas.errors import ExternalToolError
from clip_atlas.schema import Chapter, Keyframe

logger = logging.getLogger(__name__)

FFMPEG_TIMEOUT_SEC = 300
VERSION_RE = re.compile(r"ffmpeg version\s+n?(\d+)\.(\d+)", re.IGNORECASE)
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
        cmd = build_scene_command(exe, media_path, fps_args, out_pattern)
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

        return collect_scene_frames(Path(tmp), proc.stderr, active_chapters)


def _extract_single_frame(media_path: Path, ts_ms: int, ffmpeg_bin: str) -> bytes | None:
    exe = resolve_ffmpeg(ffmpeg_bin)
    sec = max(0.0, ts_ms / 1000.0)
    with tempfile.TemporaryDirectory(prefix="clip_atlas_fb_") as tmp:
        out_file = Path(tmp) / "shot.png"
        cmd = build_single_command(exe, media_path, sec, out_file)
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


def _fallback_uniform_frames(
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    ffmpeg_bin: str,
) -> list[RawFrame]:
    unique_times = build_fallback_targets(chapters, duration_ms)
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
