from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import charset_normalizer
import pysubs2

from clip_atlas.errors import InputError
from clip_atlas.schema import Cue

logger = logging.getLogger(__name__)

ASS_TAG_RE = re.compile(r"\{[^}]*\}")
VTT_TIME_TAG_RE = re.compile(r"<\d{2}:\d{2}:\d{2}\.\d{3}>")
VTT_CUE_TAG_RE = re.compile(r"</?c(?:\.[^>]*)?>", re.IGNORECASE)
SAFE_STYLE_TAG_RE = re.compile(r"</?(?:b|i|u|s|font|ruby|rt|c|v)(?:\s+[^>]*)?>", re.IGNORECASE)
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
LATIN_RE = re.compile(r"[A-Za-z]{2,}")
SHORT_MERGE_GAP_MS = 250
SHORT_FRAGMENT_LEN = 12
BILINGUAL_LINE_COUNT = 2
MIN_MERGE_CUES = 2
BILINGUAL_RATIO_THRESHOLD = 0.4
SENTENCE_ENDINGS = (".", "!", "?", "\u3002", "\uff01", "\uff1f")


@dataclass
class _RawEntry:
    start_ms: int
    end_ms: int
    lines: list[str]


def decode_subtitle_bytes(raw: bytes) -> str:
    """Detect encoding and decode raw subtitle bytes cleanly."""
    if not raw or not raw.strip():
        raise InputError("Subtitle file is empty.")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        logger.debug("Subtitle is not pure UTF-8; probing charset.")
    match = charset_normalizer.from_bytes(raw).best()
    if match is not None:
        return str(match)
    return raw.decode("gb18030", errors="replace")


def _clean_text_lines(raw_text: str) -> list[str]:
    normalized = raw_text.replace("\\N", "\n").replace("\\n", "\n").replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for line in normalized.split("\n"):
        no_ass = ASS_TAG_RE.sub("", line)
        no_vtt = VTT_TIME_TAG_RE.sub("", no_ass)
        no_style = SAFE_STYLE_TAG_RE.sub("", no_vtt)
        compact = " ".join(no_style.split()).strip()
        if compact:
            cleaned_lines.append(compact)
    return cleaned_lines


def _dedupe_rolling_entries(entries: list[_RawEntry]) -> list[_RawEntry]:
    """Remove YouTube rolling-caption line overlaps and merge adjacent duplicates."""
    result: list[_RawEntry] = []
    prev_tail_line = ""
    for entry in entries:
        lines = list(entry.lines)
        if prev_tail_line and lines and lines[0] == prev_tail_line:
            lines = lines[1:]
        if not lines:
            if result:
                result[-1].end_ms = max(result[-1].end_ms, entry.end_ms)
            continue
        prev_tail_line = entry.lines[-1]
        if result and result[-1].lines == lines:
            result[-1].end_ms = max(result[-1].end_ms, entry.end_ms)
            continue
        result.append(_RawEntry(start_ms=entry.start_ms, end_ms=entry.end_ms, lines=lines))
    return result


def _is_bilingual_pair(first: str, second: str) -> bool:
    first_cjk = bool(CJK_RE.search(first))
    second_cjk = bool(CJK_RE.search(second))
    first_lat = bool(LATIN_RE.search(first))
    second_lat = bool(LATIN_RE.search(second))
    return (first_cjk and not second_cjk and second_lat) or (
        second_cjk and not first_cjk and first_lat
    )


def _split_lines_to_cue(idx: int, entry: _RawEntry) -> tuple[Cue, bool]:
    if len(entry.lines) == BILINGUAL_LINE_COUNT and _is_bilingual_pair(
        entry.lines[0], entry.lines[1]
    ):
        return (
            Cue(
                id=idx,
                start_ms=entry.start_ms,
                end_ms=entry.end_ms,
                text_primary=entry.lines[0],
                text_secondary=entry.lines[1],
            ),
            True,
        )
    return (
        Cue(
            id=idx,
            start_ms=entry.start_ms,
            end_ms=entry.end_ms,
            text_primary=" ".join(entry.lines),
        ),
        False,
    )


def _merge_short_fragments(cues: list[Cue]) -> list[Cue]:
    if len(cues) < MIN_MERGE_CUES:
        return cues
    merged: list[Cue] = [cues[0]]
    for cue in cues[1:]:
        prev = merged[-1]
        gap = cue.start_ms - prev.end_ms
        can_merge = (
            prev.text_secondary is None
            and cue.text_secondary is None
            and 0 <= gap <= SHORT_MERGE_GAP_MS
            and len(prev.text_primary) < SHORT_FRAGMENT_LEN
            and not prev.text_primary.endswith(SENTENCE_ENDINGS)
        )
        if can_merge:
            merged[-1] = Cue(
                id=prev.id,
                start_ms=prev.start_ms,
                end_ms=max(prev.end_ms, cue.end_ms),
                text_primary=f"{prev.text_primary} {cue.text_primary}",
            )
        else:
            merged.append(cue)
    return [cue.model_copy(update={"id": i}) for i, cue in enumerate(merged)]


def parse_subtitle_file(subtitle_path: Path) -> tuple[list[Cue], bool]:
    """Parse, clean, deduplicate, sort, and structure cues from SRT/VTT/ASS."""
    if not subtitle_path.is_file():
        raise InputError(f"Subtitle file not found: {subtitle_path}")
    text = decode_subtitle_bytes(subtitle_path.read_bytes())
    precleaned = VTT_CUE_TAG_RE.sub("", VTT_TIME_TAG_RE.sub("", text))
    try:
        subs = pysubs2.SSAFile.from_string(precleaned)
    except Exception as exc:
        raise InputError(f"Failed to parse subtitle '{subtitle_path.name}': {exc}") from exc

    raw_entries: list[_RawEntry] = []
    for event in subs.events:
        if event.is_comment:
            continue
        lines = _clean_text_lines(event.text)
        if not lines:
            continue
        start_ms = max(0, int(event.start))
        end_ms = max(0, int(event.end))
        if end_ms < start_ms:
            start_ms, end_ms = end_ms, start_ms
        raw_entries.append(_RawEntry(start_ms=start_ms, end_ms=end_ms, lines=lines))

    raw_entries.sort(key=lambda item: (item.start_ms, item.end_ms))
    deduped = _dedupe_rolling_entries(raw_entries)
    cues: list[Cue] = []
    bilingual_hits = 0
    for idx, entry in enumerate(deduped):
        cue, is_bi = _split_lines_to_cue(idx, entry)
        if is_bi:
            bilingual_hits += 1
        cues.append(cue)
    final_cues = _merge_short_fragments(cues)
    is_bilingual = bool(final_cues) and (
        bilingual_hits / len(final_cues) >= BILINGUAL_RATIO_THRESHOLD
    )
    logger.info("Parsed %d cleaned cues from %s", len(final_cues), subtitle_path.name)
    return final_cues, is_bilingual
