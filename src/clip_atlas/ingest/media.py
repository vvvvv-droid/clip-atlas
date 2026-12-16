from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from clip_atlas.errors import ExternalToolError
from clip_atlas.ingest.subtitles import parse_subtitle_file
from clip_atlas.schema import Cue, MediaBundle, ParsedMedia, RawChapter, SourceKind

logger = logging.getLogger(__name__)
FFPROBE_TIMEOUT_SEC = 30
DUAL_TRACK_COUNT = 2
BILINGUAL_SYNC_TOLERANCE_MS = 600
MIN_DUAL_SYNC_RATIO = 0.5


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
        return round(num / den, 4) if den > 0 and num > 0 else None
    try:
        val = float(rate_str)
    except ValueError:
        return None
    return round(val, 4) if val > 0 else None


def _extract_chapters(raw_chapters: object) -> list[RawChapter]:
    if not isinstance(raw_chapters, list):
        return []
    chapters: list[RawChapter] = []
    for idx, item in enumerate(raw_chapters):
        if not isinstance(item, dict):
            continue
        try:
            start_s = float(item.get("start_time", 0.0))
            end_s = float(item.get("end_time", start_s))
        except (TypeError, ValueError):
            continue
        start_ms = max(0, round(start_s * 1000))
        end_ms = max(start_ms, round(end_s * 1000))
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
    found = shutil.which(name)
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
    except subprocess.TimeoutExpired as exc:
        raise ExternalToolError(f"ffprobe timed out after {FFPROBE_TIMEOUT_SEC}s") from exc

    if proc.returncode != 0:
        raise ExternalToolError(f"ffprobe failed (exit {proc.returncode}): {proc.stderr.strip()}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ExternalToolError(f"ffprobe returned invalid JSON: {exc}") from exc

    fmt = payload.get("format") if isinstance(payload, dict) else {}
    raw_dur = fmt.get("duration", 0) if isinstance(fmt, dict) else 0
    try:
        duration_ms = max(0, round(float(raw_dur) * 1000))
    except (TypeError, ValueError):
        duration_ms = 0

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
        paired = _try_pair_dual_tracks(tracks[0][0], tracks[1][0])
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
