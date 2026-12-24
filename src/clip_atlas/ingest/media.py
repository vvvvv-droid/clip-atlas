from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from clip_atlas.errors import ExternalToolError
from clip_atlas.ingest.subtitles import parse_subtitle_file
from clip_atlas.schema import MAX_DURATION_MS, Cue, MediaBundle, ParsedMedia, RawChapter, SourceKind

logger = logging.getLogger(__name__)
FFPROBE_TIMEOUT_SEC = 30
DUAL_TRACK_COUNT = 2
BILINGUAL_SYNC_TOLERANCE_MS = 600
MIN_DUAL_SYNC_RATIO = 0.5
MAX_FPS = 1000.0


@dataclass(frozen=True)
class MediaProbeResult:
    duration_ms: int
    fps: float | None
    has_video: bool
    chapters: list[RawChapter] = field(default_factory=list)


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
        ratio = num / den
        return round(ratio, 4) if math.isfinite(ratio) and 0 < ratio <= MAX_FPS else None
    try:
        val = float(rate_str)
    except ValueError:
        return None
    return round(val, 4) if math.isfinite(val) and 0 < val <= MAX_FPS else None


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


def _resolve_binary(name: str) -> str:
    candidate = Path(name)
    if candidate.is_file():
        return str(candidate)
    sibling_dir = str(Path(sys.executable).resolve().parent)
    found = shutil.which(name) or shutil.which(name, path=sibling_dir)
    if not found:
        raise ExternalToolError(f"Required external binary '{name}' was not found on PATH.")
    return found


def probe_media(media_path: Path, ffprobe_bin: str = "ffprobe") -> MediaProbeResult:
    """Probe duration_ms, fps, video presence, and container chapters via ffprobe."""
    exe = _resolve_binary(ffprobe_bin)
    cmd = [
        exe,
        "-v",
        "quiet",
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
    except json.JSONDecodeError as exc:
        raise ExternalToolError(f"ffprobe returned invalid JSON: {exc}") from exc

    fmt = payload.get("format") if isinstance(payload, dict) else {}
    raw_dur = fmt.get("duration", 0) if isinstance(fmt, dict) else 0
    duration_ms = _parse_duration_ms(raw_dur)

    streams = payload.get("streams") if isinstance(payload, dict) else []
    has_video, fps = _extract_video_fps(streams)
    chapters = _extract_chapters(payload.get("chapters") if isinstance(payload, dict) else [])
    return MediaProbeResult(
        duration_ms=duration_ms, fps=fps, has_video=has_video, chapters=chapters
    )


def _try_pair_dual_tracks(primary: list[Cue], secondary: list[Cue]) -> list[Cue] | None:
    if not primary or not secondary:
        return None
    primary = sorted(primary, key=lambda c: (c.start_ms, c.end_ms))
    secondary = sorted(secondary, key=lambda c: (c.start_ms, c.end_ms))
    used_sec: set[int] = set()
    paired: list[Cue] = []
    matches = 0
    sec_cursor = 0
    for p_cue in primary:
        while (
            sec_cursor < len(secondary)
            and secondary[sec_cursor].start_ms < p_cue.start_ms - BILINGUAL_SYNC_TOLERANCE_MS
        ):
            sec_cursor += 1
        best_idx: int | None = None
        best_delta = BILINGUAL_SYNC_TOLERANCE_MS + 1
        for idx in range(sec_cursor, len(secondary)):
            delta = abs(secondary[idx].start_ms - p_cue.start_ms)
            if secondary[idx].start_ms > p_cue.start_ms + BILINGUAL_SYNC_TOLERANCE_MS:
                break
            if idx not in used_sec and delta < best_delta:
                best_delta = delta
                best_idx = idx
        if best_idx is not None:
            used_sec.add(best_idx)
            s_cue = secondary[best_idx]
            matches += 1
            paired.append(
                p_cue.model_copy(
                    update={
                        "end_ms": max(p_cue.end_ms, s_cue.end_ms),
                        "text_secondary": s_cue.text_primary,
                    }
                )
            )
        else:
            paired.append(p_cue)
    min_len = min(len(primary), len(secondary))
    if matches / min_len < MIN_DUAL_SYNC_RATIO:
        return None
    leftovers = [s for idx, s in enumerate(secondary) if idx not in used_sec]
    return [*paired, *leftovers]


def _flatten_monolingual_track(cues: list[Cue]) -> list[Cue]:
    return [
        cue.model_copy(
            update={
                "text_primary": f"{cue.text_primary} {cue.text_secondary}".strip(),
                "text_secondary": None,
            }
        )
        if cue.text_secondary is not None
        else cue
        for cue in cues
    ]


def _is_duplicate_track(primary: list[Cue], secondary: list[Cue]) -> bool:
    if not primary or len(primary) != len(secondary):
        return False
    p_norm = [" ".join(c.text_primary.split()).lower() for c in primary]
    s_norm = [" ".join(c.text_primary.split()).lower() for c in secondary]
    same = sum(1 for a, b in zip(p_norm, s_norm, strict=True) if a == b)
    return same / len(primary) >= MIN_DUAL_SYNC_RATIO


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
                "duration_ms": probe.duration_ms,
                "fps": probe.fps,
                "embedded_chapters": merged_chapters,
            }
        )

    tracks = [parse_subtitle_file(Path(sub_str)) for sub_str in updated.subtitle_paths]
    all_cues: list[Cue] = []
    any_bilingual = any(is_bi for _, is_bi in tracks)
    if len(tracks) == DUAL_TRACK_COUNT and not any_bilingual:
        primary_track = _flatten_monolingual_track(tracks[0][0])
        secondary_track = _flatten_monolingual_track(tracks[1][0])
        if _is_duplicate_track(primary_track, secondary_track):
            all_cues = list(primary_track)
        else:
            paired = _try_pair_dual_tracks(primary_track, secondary_track)
            if paired is not None:
                all_cues = paired
                any_bilingual = True
    if not all_cues:
        for cues, _ in tracks:
            all_cues.extend(cues)

    all_cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    reindexed = [c.model_copy(update={"id": i}) for i, c in enumerate(all_cues)]
    if updated.duration_ms == 0 and reindexed:
        updated = updated.model_copy(update={"duration_ms": max(c.end_ms for c in reindexed)})
    return ParsedMedia(bundle=updated, is_bilingual=any_bilingual, cues=reindexed)
