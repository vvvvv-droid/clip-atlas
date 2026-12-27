from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import charset_normalizer
import pysubs2

from clip_atlas.errors import InputError
from clip_atlas.schema import CJK_CHAR_RANGE, MAX_SUBTITLE_BYTES, Cue

logger = logging.getLogger(__name__)

ASS_TAG_RE = re.compile(r"\{[^}]*\}")
VTT_TIME_TAG_RE = re.compile(r"<(?:\d{1,3}:)?\d{2}:\d{2}\.\d{3}>")
VTT_CUE_TAG_RE = re.compile(r"</?c(?:\.[^>]*)?>", re.IGNORECASE)
BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
ASS_SNIFF_INFO_RE = re.compile(r"^\[Script Info\]", re.IGNORECASE | re.MULTILINE)
ASS_SNIFF_EVENTS_RE = re.compile(r"^\[Events\]", re.IGNORECASE | re.MULTILINE)
ASS_FORMATS = frozenset({"ass", "ssa"})
CJK_RE = re.compile(f"[{CJK_CHAR_RANGE}]")
LATIN_RE = re.compile(r"[A-Za-z]{2,}")
ROLLING_MAX_GAP_MS = 1500
SHORT_MERGE_GAP_MS = 250
SHORT_MERGE_OVERLAP_MS = -100
SHORT_FRAGMENT_LEN = 12
BILINGUAL_LINE_COUNT = 2
MIN_MERGE_CUES = 2
BILINGUAL_RATIO_THRESHOLD = 0.4
SENTENCE_ENDINGS = (".", "!", "?", "\u3002", "\uff01", "\uff1f")
FORMAT_HINTS: dict[str, str] = {
    ".srt": "srt",
    ".vtt": "vtt",
    ".ass": "ass",
    ".ssa": "ssa",
}


@dataclass
class _RawEntry:
    start_ms: int
    end_ms: int
    lines: list[str]


def _decode_with_bom(raw: bytes) -> str | None:
    bom_map = (
        ((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"), "utf-32"),
        ((b"\xef\xbb\xbf",), "utf-8-sig"),
        ((b"\xff\xfe", b"\xfe\xff"), "utf-16"),
    )
    for prefixes, encoding in bom_map:
        if raw.startswith(prefixes):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                logger.debug("Corrupt %s BOM payload; falling back to charset probe.", encoding)
                return None
    return None


def decode_subtitle_bytes(raw: bytes) -> str:
    """Detect encoding (including UTF-8/16/32 BOMs and GBK/Shift-JIS) and decode cleanly."""
    if not raw or not raw.strip():
        raise InputError("Subtitle file is empty.")
    decoded = _decode_with_bom(raw)
    if decoded is None and b"\x00" not in raw:
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            logger.debug("Subtitle is not pure UTF-8; probing charset.")
    if decoded is None:
        match = charset_normalizer.from_bytes(raw).best()
        decoded = str(match) if match is not None else raw.decode("gb18030", errors="replace")
    if not decoded.strip():
        raise InputError("Subtitle file is empty.")
    return decoded


def _clean_text_lines(raw_text: str, *, allow_ass_soft_break: bool = False) -> list[str]:
    normalized = (
        BR_TAG_RE.sub("\n", raw_text)
        .replace("\\N", "\n")
        .replace("\\h", " ")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    if allow_ass_soft_break:
        normalized = normalized.replace("\\n", "\n")
    cleaned_lines: list[str] = []
    for line in normalized.split("\n"):
        no_ass = ASS_TAG_RE.sub("", line)
        no_vtt = VTT_TIME_TAG_RE.sub("", no_ass)
        no_tags = HTML_TAG_RE.sub("", no_vtt)
        unescaped = html.unescape(no_tags).replace("\xa0", " ")
        compact = " ".join(unescaped.split()).strip()
        if compact:
            cleaned_lines.append(compact)
    return cleaned_lines


def _rolling_overlap_len(prev_lines: list[str], curr_lines: list[str]) -> int:
    max_k = min(len(prev_lines), len(curr_lines))
    for k in range(max_k, 0, -1):
        if prev_lines[-k:] == curr_lines[:k]:
            return k
    return 0


def _dedupe_rolling_entries(entries: list[_RawEntry]) -> list[_RawEntry]:
    """Remove adjacent YouTube rolling-caption overlaps without bridging distant repeats."""
    result: list[_RawEntry] = []
    prev_raw_lines: list[str] = []
    prev_end_ms = -1
    for entry in entries:
        is_adjacent = prev_end_ms >= 0 and (entry.start_ms - prev_end_ms) <= ROLLING_MAX_GAP_MS
        if not is_adjacent:
            prev_raw_lines = []
        overlap = _rolling_overlap_len(prev_raw_lines, entry.lines)
        lines = entry.lines[overlap:]
        prev_raw_lines = entry.lines
        prev_end_ms = max(prev_end_ms, entry.end_ms) if is_adjacent else entry.end_ms
        if not lines:
            if result and is_adjacent:
                result[-1].end_ms = max(result[-1].end_ms, entry.end_ms)
            continue
        if result and is_adjacent and result[-1].lines == lines:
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


def _split_lines_to_cue(idx: int, entry: _RawEntry) -> Cue:
    if len(entry.lines) == BILINGUAL_LINE_COUNT and _is_bilingual_pair(
        entry.lines[0], entry.lines[1]
    ):
        return Cue(
            id=idx,
            start_ms=entry.start_ms,
            end_ms=entry.end_ms,
            text_primary=entry.lines[0],
            text_secondary=entry.lines[1],
        )
    return Cue(
        id=idx,
        start_ms=entry.start_ms,
        end_ms=entry.end_ms,
        text_primary=" ".join(entry.lines),
    )


def _join_fragments(left: str, right: str) -> str:
    if left and right and CJK_RE.search(left[-1]) and CJK_RE.search(right[0]):
        return f"{left}{right}"
    return f"{left} {right}"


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
            and SHORT_MERGE_OVERLAP_MS <= gap <= SHORT_MERGE_GAP_MS
            and len(prev.text_primary) < SHORT_FRAGMENT_LEN
            and not prev.text_primary.endswith(SENTENCE_ENDINGS)
        )
        if can_merge:
            merged[-1] = Cue(
                id=prev.id,
                start_ms=prev.start_ms,
                end_ms=max(prev.end_ms, cue.end_ms),
                text_primary=_join_fragments(prev.text_primary, cue.text_primary),
            )
        else:
            merged.append(cue)
    if len(merged) == len(cues):
        return merged
    return [
        cue if cue.id == i else cue.model_copy(update={"id": i}) for i, cue in enumerate(merged)
    ]


def _sniff_subtitle_format(precleaned: str) -> str | None:
    if precleaned.lstrip().startswith("WEBVTT"):
        return "vtt"
    if ASS_SNIFF_INFO_RE.search(precleaned) and ASS_SNIFF_EVENTS_RE.search(precleaned):
        return "ass"
    return None


def _load_pysubs2(precleaned: str, suffix: str) -> tuple[pysubs2.SSAFile, str]:
    try:
        fmt = str(pysubs2.formats.autodetect_format(precleaned))
        return pysubs2.SSAFile.from_string(precleaned, format_=fmt), fmt
    except pysubs2.exceptions.FormatAutodetectionError:
        hinted = _sniff_subtitle_format(precleaned) or FORMAT_HINTS.get(suffix)
        if hinted is not None:
            return pysubs2.SSAFile.from_string(precleaned, format_=hinted), hinted
        raise


def parse_subtitle_file(subtitle_path: Path) -> tuple[list[Cue], bool]:
    """Parse, clean, deduplicate, sort, and structure cues from SRT/VTT/ASS."""
    if not subtitle_path.is_file():
        raise InputError(f"Subtitle file not found: {subtitle_path}")
    with subtitle_path.open("rb") as fh:
        raw = fh.read(MAX_SUBTITLE_BYTES + 1)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise InputError(
            f"Subtitle file exceeds {MAX_SUBTITLE_BYTES} byte cap: {subtitle_path.name}"
        )
    text = decode_subtitle_bytes(raw)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    no_vtt = VTT_CUE_TAG_RE.sub("", VTT_TIME_TAG_RE.sub("", normalized))
    precleaned = BR_TAG_RE.sub(r"\\N", no_vtt)
    try:
        subs, fmt = _load_pysubs2(precleaned, subtitle_path.suffix.lower())
    except Exception as exc:
        raise InputError(f"Failed to parse subtitle '{subtitle_path.name}': {exc}") from exc

    is_ass = fmt in ASS_FORMATS
    raw_entries: list[_RawEntry] = []
    for event in subs.events:
        if event.is_comment:
            continue
        lines = _clean_text_lines(event.text, allow_ass_soft_break=is_ass)
        if not lines:
            continue
        start_ms = max(0, int(event.start))
        end_ms = max(0, int(event.end))
        if end_ms < start_ms:
            start_ms, end_ms = end_ms, start_ms
        raw_entries.append(_RawEntry(start_ms=start_ms, end_ms=end_ms, lines=lines))

    raw_entries.sort(key=lambda item: (item.start_ms, item.end_ms))
    deduped = _dedupe_rolling_entries(raw_entries)
    cues = [_split_lines_to_cue(idx, entry) for idx, entry in enumerate(deduped)]
    final_cues = _merge_short_fragments(cues)
    bilingual_hits = sum(1 for c in final_cues if c.text_secondary is not None)
    is_bilingual = bool(final_cues) and (
        bilingual_hits / len(final_cues) >= BILINGUAL_RATIO_THRESHOLD
    )
    logger.info("Parsed %d cleaned cues from %s", len(final_cues), subtitle_path.name)
    return final_cues, is_bilingual
