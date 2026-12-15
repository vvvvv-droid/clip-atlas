from __future__ import annotations

import base64
import io
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import imagehash
from PIL import Image

from clip_atlas.errors import ExternalToolError
from clip_atlas.schema import Chapter, Keyframe

logger = logging.getLogger(__name__)

FFMPEG_TIMEOUT_SEC = 300
PHASH_DUPLICATE_DISTANCE = 6
MAX_KEYFRAMES = 120
MAX_FRAME_BUDGET_CAP = 1_800_000
SAFETY_MARGIN_BYTES = 100_000
MAX_HTML_BYTES_DEFAULT = 2_500_000
QUALITY_TIERS: tuple[tuple[int, int], ...] = (
    (480, 62),
    (480, 48),
    (360, 42),
)
PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
VERSION_RE = re.compile(r"ffmpeg version\s+n?(\d+)\.(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class RawFrame:
    timestamp_ms: int
    chapter_id: int
    image_bytes: bytes
    phash: str
    score: float = 1.0


def resolve_ffmpeg(ffmpeg_bin: str = "ffmpeg") -> str:
    candidate = Path(ffmpeg_bin)
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(ffmpeg_bin)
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
    except subprocess.TimeoutExpired as exc:
        raise ExternalToolError("ffmpeg -version timed out") from exc
    first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
    match = VERSION_RE.search(first_line)
    if match:
        major, minor = int(match.group(1)), int(match.group(2))
        if (major, minor) < (5, 1):
            return ["-vsync", "vfr"]
    return ["-fps_mode", "vfr"]


def _encode_webp_data_uri(raw_bytes: bytes, width: int, quality: int) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        if rgb.width > width:
            ratio = width / float(rgb.width)
            new_h = max(1, round(rgb.height * ratio))
            rgb = rgb.resize((width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="WEBP", quality=quality, method=4)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/webp;base64,{encoded}"


def _compute_phash(raw_bytes: bytes) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        return str(imagehash.phash(img))


def _dedupe_by_phash(frames: list[RawFrame]) -> list[RawFrame]:
    kept: list[RawFrame] = []
    kept_hashes: list[imagehash.ImageHash] = []
    for frame in frames:
        curr_hash = imagehash.hex_to_hash(frame.phash)
        if any((curr_hash - prev) <= PHASH_DUPLICATE_DISTANCE for prev in kept_hashes):
            continue
        kept.append(frame)
        kept_hashes.append(curr_hash)
    return kept


def _assign_chapter_id(timestamp_ms: int, chapters: list[Chapter]) -> int:
    if not chapters:
        return 0
    for ch in chapters:
        if ch.start_ms <= timestamp_ms <= ch.end_ms:
            return ch.id
    closest = min(chapters, key=lambda c: abs(c.start_ms - timestamp_ms))
    return closest.id


def _extract_scene_frames(
    media_path: Path,
    chapters: list[Chapter],
    ffmpeg_bin: str,
) -> list[RawFrame]:
    exe = resolve_ffmpeg(ffmpeg_bin)
    fps_args = detect_ffmpeg_fps_mode(exe)
    with tempfile.TemporaryDirectory(prefix="clip_atlas_sc_") as tmp:
        out_pattern = str(Path(tmp) / "frame_%04d.png")
        cmd = [
            exe,
            "-hide_banner",
            "-i",
            str(media_path),
            "-vf",
            "select='gt(scene,0.3)',showinfo",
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
        except subprocess.TimeoutExpired as exc:
            msg = f"ffmpeg scene extraction timed out ({FFMPEG_TIMEOUT_SEC}s)"
            raise ExternalToolError(msg) from exc

        if proc.returncode != 0:
            raise ExternalToolError(f"ffmpeg failed (exit {proc.returncode}): {proc.stderr[-400:]}")

        timestamps = [round(float(m) * 1000) for m in PTS_TIME_RE.findall(proc.stderr)]
        png_files = sorted(Path(tmp).glob("frame_*.png"))
        frames: list[RawFrame] = []
        for idx, png in enumerate(png_files):
            ts_ms = timestamps[idx] if idx < len(timestamps) else idx * 1000
            raw_bytes = png.read_bytes()
            frames.append(
                RawFrame(
                    timestamp_ms=ts_ms,
                    chapter_id=_assign_chapter_id(ts_ms, chapters),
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
        except subprocess.TimeoutExpired as exc:
            raise ExternalToolError("ffmpeg fallback frame capture timed out") from exc
        if proc.returncode != 0 or not out_file.is_file():
            return None
        return out_file.read_bytes()


def _fallback_uniform_frames(
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    ffmpeg_bin: str,
) -> list[RawFrame]:
    target_times: list[tuple[int, int]] = []
    if chapters:
        for ch in chapters:
            target_times.append((ch.start_ms, ch.id))
    else:
        step = max(1000, duration_ms // 4) if duration_ms > 0 else 1000
        for i in range(4):
            ts = min(max(0, duration_ms - 200), i * step)
            target_times.append((ts, 0))

    frames: list[RawFrame] = []
    for ts_ms, ch_id in target_times[:MAX_KEYFRAMES]:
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


def compute_dynamic_frame_budget(
    text_overhead_bytes: int,
    max_total_html_bytes: int = MAX_HTML_BYTES_DEFAULT,
) -> int:
    """v3.0 dynamic remaining budget: guarantees HTML never exceeds 2.5 MB."""
    remaining = max(0, max_total_html_bytes - text_overhead_bytes - SAFETY_MARGIN_BYTES)
    return min(MAX_FRAME_BUDGET_CAP, remaining)


def _select_within_cap(frames: list[RawFrame]) -> list[RawFrame]:
    if len(frames) <= MAX_KEYFRAMES:
        return frames
    first_by_chapter: dict[int, RawFrame] = {}
    rest: list[RawFrame] = []
    for frame in frames:
        if frame.chapter_id not in first_by_chapter:
            first_by_chapter[frame.chapter_id] = frame
        else:
            rest.append(frame)
    rest.sort(key=lambda f: f.score, reverse=True)
    budget = max(0, MAX_KEYFRAMES - len(first_by_chapter))
    selected = [*first_by_chapter.values(), *rest[:budget]]
    selected.sort(key=lambda f: f.timestamp_ms)
    return selected


def allocate_keyframe_budget(frames: list[RawFrame], budget_bytes: int) -> list[Keyframe]:
    """Deterministically encode and downshift WebP keyframes to fit budget_bytes."""
    if not frames or budget_bytes <= 0:
        return []
    candidates = _select_within_cap(frames)
    encoded: list[tuple[RawFrame, str]] = []
    for width, quality in QUALITY_TIERS:
        encoded = [(f, _encode_webp_data_uri(f.image_bytes, width, quality)) for f in candidates]
        total = sum(len(uri.encode("ascii")) for _, uri in encoded)
        if total <= budget_bytes:
            break

    # Final deterministic thinning if lowest tier still exceeds tight budget
    while encoded and sum(len(uri.encode("ascii")) for _, uri in encoded) > budget_bytes:
        if len(encoded) == 1:
            encoded = []
            break
        encoded = [item for idx, item in enumerate(encoded) if idx % 2 == 0]

    return [
        Keyframe(
            id=idx,
            timestamp_ms=frame.timestamp_ms,
            chapter_id=frame.chapter_id,
            webp_base64=uri,
            phash=frame.phash,
        )
        for idx, (frame, uri) in enumerate(encoded)
    ]


def extract_keyframes(
    media_path: Path,
    chapters: list[Chapter],
    duration_ms: int,
    budget_bytes: int,
    ffmpeg_bin: str = "ffmpeg",
) -> list[Keyframe]:
    """Extract scene + fallback keyframes, deduplicate via pHash, and fit budget."""
    scene_frames = _extract_scene_frames(media_path, chapters, ffmpeg_bin)
    deduped = _dedupe_by_phash(scene_frames)
    min_needed = max(1, len(chapters))
    if len(deduped) < min_needed:
        fallback = _fallback_uniform_frames(media_path, chapters, duration_ms, ffmpeg_bin)
        combined = sorted([*deduped, *fallback], key=lambda f: f.timestamp_ms)
        deduped = _dedupe_by_phash(combined) if len(combined) > min_needed else combined
    return allocate_keyframe_budget(deduped, budget_bytes)
