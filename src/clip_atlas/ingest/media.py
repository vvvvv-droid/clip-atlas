from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.ingest.subtitles import parse_subtitle_file
from clip_atlas.ingest.tracks import _flatten_monolingual_track as _flatten_monolingual_track
from clip_atlas.ingest.tracks import _is_duplicate_track as _is_duplicate_track
from clip_atlas.ingest.tracks import _try_pair_dual_tracks as _try_pair_dual_tracks
from clip_atlas.ingest.tracks import merge_parsed_tracks
from clip_atlas.schema import MAX_DURATION_MS, Cue, MediaBundle, ParsedMedia, RawChapter, SourceKind
from clip_atlas.toolpath import resolve_safe_binary

logger = logging.getLogger(__name__)
FFPROBE_TIMEOUT_SEC = 30
MAX_FPS = 1000.0
TAG_DURATION_PARTS = 3


@dataclass(frozen=True)
class MediaProbeResult:
    duration_ms: int
    fps: float | None
    has_video: bool
    chapters: list[RawChapter] = field(default_factory=list)


def _finalize_fps(val: float) -> float | None:
    if not math.isfinite(val) or val <= 0 or val > MAX_FPS:
        return None
    rounded = round(val, 4)
    return rounded if rounded > 0 else None


def _parse_fps(rate_str: str) -> float | None:
    if not rate_str or rate_str in {"0/0", "N/A"}:
        return None
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return None
        if not (math.isfinite(num) and math.isfinite(den) and den > 0 and num > 0):
            return None
        return _finalize_fps(num / den)
    try:
        val = float(rate_str)
    except ValueError:
        return None
    return _finalize_fps(val)


def _parse_duration_ms(raw_dur: object) -> int:
    if isinstance(raw_dur, bool) or not isinstance(raw_dur, int | float | str):
        return 0
    try:
        val = float(raw_dur)
    except ValueError:
        return 0
    if not math.isfinite(val) or val < 0:
        return 0
    scaled = val * 1000
    if not math.isfinite(scaled) or scaled > MAX_DURATION_MS:
        return 0
    return round(scaled)


def _parse_chapter_bounds(item: dict[object, object]) -> tuple[int, int] | None:
    raw_start = item.get("start_time", 0.0)
    raw_end = item.get("end_time")
    if isinstance(raw_start, bool) or isinstance(raw_end, bool):
        return None
    if not isinstance(raw_start, int | float | str):
        return None
    if raw_end is not None and not isinstance(raw_end, int | float | str):
        return None
    try:
        start_s = float(raw_start)
        end_s = start_s if raw_end is None else float(raw_end)
    except ValueError:
        return None
    start_scaled = start_s * 1000
    end_scaled = end_s * 1000
    valid = (
        math.isfinite(start_scaled)
        and math.isfinite(end_scaled)
        and start_scaled <= MAX_DURATION_MS
        and end_scaled <= MAX_DURATION_MS
    )
    if not valid:
        return None
    start_ms = max(0, round(start_scaled))
    return start_ms, max(start_ms, round(end_scaled))


def _extract_chapters(raw_chapters: object) -> list[RawChapter]:
    if not isinstance(raw_chapters, list):
        return []
    chapters: list[RawChapter] = []
    for idx, item in enumerate(raw_chapters):
        if not isinstance(item, dict):
            continue
        bounds = _parse_chapter_bounds(item)
        if bounds is None:
            continue
        start_ms, end_ms = bounds
        tags = item.get("tags")
        title = ""
        if isinstance(tags, dict):
            raw_title = tags.get("title")
            if isinstance(raw_title, str):
                title = raw_title.strip()
        chapters.append(
            RawChapter(title=title or f"Chapter {idx + 1}", start_ms=start_ms, end_ms=end_ms)
        )
    chapters.sort(key=lambda c: (c.start_ms, c.end_ms))
    return chapters


def _extract_video_fps(streams: object) -> tuple[bool, float | None]:
    if not isinstance(streams, list):
        return False, None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        disp = stream.get("disposition")
        if isinstance(disp, dict) and disp.get("attached_pic") == 1:
            continue
        if stream.get("codec_type") == "video":
            avg = stream.get("avg_frame_rate")
            raw = stream.get("r_frame_rate")
            fps = _parse_fps(str(avg or "")) or _parse_fps(str(raw or ""))
            return True, fps
    return False, None


def _parse_tag_duration_ms(raw: object) -> int:
    if not isinstance(raw, str):
        return 0
    parts = raw.strip().split(":")
    if len(parts) != TAG_DURATION_PARTS:
        return 0
    try:
        hours, mins, secs = int(parts[0]), int(parts[1]), float(parts[2])
    except ValueError:
        return 0
    if hours < 0 or mins < 0 or not math.isfinite(secs) or secs < 0:
        return 0
    return _parse_duration_ms(hours * 3600 + mins * 60 + secs)


def _extract_stream_duration_ms(streams: object) -> int:
    if not isinstance(streams, list):
        return 0
    best = 0
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        cand = _parse_duration_ms(stream.get("duration", 0))
        if cand == 0:
            tags = stream.get("tags")
            if isinstance(tags, dict):
                cand = _parse_tag_duration_ms(tags.get("DURATION") or tags.get("duration"))
        best = max(best, cand)
    return best


def _resolve_binary(name: str) -> str:
    found = resolve_safe_binary(name, which_fn=shutil.which)
    if not found:
        raise ExternalToolError(f"Required external binary '{name}' was not found on PATH.")
    return found


def probe_media(media_path: Path, ffprobe_bin: str = "ffprobe") -> MediaProbeResult:
    """Probe duration_ms, fps, video presence, and container chapters via ffprobe."""
    exe = _resolve_binary(ffprobe_bin)
    cmd = [
        exe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        str(media_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FFPROBE_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ExternalToolError(f"ffprobe failed to execute: {exc}") from exc

    if proc.returncode != 0:
        raise ExternalToolError(f"ffprobe failed (exit {proc.returncode}): {proc.stderr.strip()}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ExternalToolError(f"ffprobe returned invalid JSON: {exc}") from exc

    fmt = payload.get("format") if isinstance(payload, dict) else {}
    raw_dur = fmt.get("duration", 0) if isinstance(fmt, dict) else 0
    duration_ms = _parse_duration_ms(raw_dur)

    streams = payload.get("streams") if isinstance(payload, dict) else []
    if duration_ms == 0:
        duration_ms = _extract_stream_duration_ms(streams)
    has_video, fps = _extract_video_fps(streams)
    chapters = _extract_chapters(payload.get("chapters") if isinstance(payload, dict) else [])
    return MediaProbeResult(
        duration_ms=duration_ms, fps=fps, has_video=has_video, chapters=chapters
    )


def _load_subtitle_tracks(subtitle_paths: list[str]) -> list[tuple[list[Cue], bool]]:
    tracks: list[tuple[list[Cue], bool]] = []
    empty_err: InputError | None = None
    for sub_str in subtitle_paths:
        try:
            tracks.append(parse_subtitle_file(Path(sub_str)))
        except InputError as exc:
            if "is empty" not in str(exc) or len(subtitle_paths) <= 1:
                raise
            empty_err = exc
            logger.warning("Skipping empty secondary subtitle file: %s", sub_str)
    if not tracks and empty_err is not None:
        raise empty_err
    return tracks


def _backfill_open_chapter_end(chapters: list[RawChapter], duration_ms: int) -> list[RawChapter]:
    if not chapters:
        return chapters
    ordered = sorted(chapters, key=lambda c: (c.start_ms, c.end_ms))
    last = ordered[-1]
    if last.end_ms == last.start_ms and duration_ms > last.end_ms:
        ordered[-1] = last.model_copy(update={"end_ms": duration_ms})
    return ordered


def ingest_bundle(bundle: MediaBundle, ffprobe_bin: str = "ffprobe") -> ParsedMedia:
    """Stage 2 pipeline: probe media + parse and clean subtitles into ParsedMedia."""
    updated = bundle
    if bundle.media_path:
        media_file = Path(bundle.media_path)
        probe = probe_media(media_file, ffprobe_bin=ffprobe_bin)
        kind = bundle.source_kind
        if kind == SourceKind.LOCAL_VIDEO and not probe.has_video:
            kind = SourceKind.LOCAL_AUDIO
        merged_chapters = bundle.embedded_chapters or probe.chapters
        updated = bundle.model_copy(
            update={
                "source_kind": kind,
                "duration_ms": probe.duration_ms or bundle.duration_ms,
                "fps": probe.fps,
                "embedded_chapters": merged_chapters,
            }
        )

    tracks = _load_subtitle_tracks(updated.subtitle_paths)
    all_cues, any_bilingual = merge_parsed_tracks(tracks)

    all_cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    reindexed = [c.model_copy(update={"id": i}) for i, c in enumerate(all_cues)]
    if updated.duration_ms == 0 and reindexed:
        inferred = max(c.end_ms for c in reindexed)
        backfilled = _backfill_open_chapter_end(updated.embedded_chapters, inferred)
        updated = updated.model_copy(
            update={"duration_ms": inferred, "embedded_chapters": backfilled}
        )
    return ParsedMedia(bundle=updated, is_bilingual=any_bilingual, cues=reindexed)
