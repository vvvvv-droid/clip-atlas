"""Live EN->ZH streaming translation controller with stateful Silero VAD,
SentenceAggregator dangling-clause stitching, anti-flicker Steady Mode,
human reading-time hints (`reading_ms`), LocalAgreement-2 prefix stabilization,
non-blocking 2-stage ASR -> Translation pipeline, idle auto-unload,
~10 Hz audio meter telemetry, cue starring/editing, and atomic persistent settings.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import heapq
import json
import logging
import math
import os
import queue
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from backend import (
    default_data_dir,
    find_demo_media,
    get_process_memory_rss_mb,
    trim_process_working_set,
)
from backend.asr_engine import (
    VALID_ASR_MODELS,
    VALID_DEVICE_MODES,
    VALID_HF_MIRROR_MODES,
    FasterWhisperASR,
    build_whisper_prompt,
    detect_gpu_info,
    is_model_cached,
)
from backend.audio_capture import (
    VALID_VAD_AGGRESSIVENESS,
    AdaptiveVADChunker,
    AudioMeterFrame,
    AudioSegment,
    MediaFileAudioSource,
    WasapiLoopbackCapture,
)
from backend.translator import (
    DEFAULT_TECH_GLOSSARY,
    VALID_SUBTITLE_PUNCTUATION,
    VALID_TRANSLATION_STYLES,
    VALID_TRANSLATOR_MODES,
    SubtitleTranslator,
    TranslatorConfig,
    format_glossary_text,
    get_preset_by_id,
    glossary_to_items,
    parse_glossary,
)

logger = logging.getLogger(__name__)

VALID_THEMES = ("light", "dark")
VALID_SUBTITLE_MODES = ("steady", "fast")
VALID_READING_PACES = ("relaxed", "balanced", "brisk")
SETTINGS_SCHEMA_VERSION = 2

_WORD_NORM_RE = re.compile(r"[^\w']+", re.UNICODE)
_SENTENCE_END_RE = re.compile(r"[.!?]+[\"'\)\]]*$")
_CLAUSE_END_RE = re.compile(r"[,;:—\-]+[\"'\)\]]*$")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_NON_CJK_STRIP_RE = re.compile(r"[\sA-Za-z0-9_]+")
_FAST_DRAFT_MIN_INTERVAL_S = 0.65

DANGLING_TAIL_WORDS: frozenset[str] = frozenset(
    {
        "between",
        "of",
        "the",
        "a",
        "an",
        "to",
        "in",
        "on",
        "for",
        "with",
        "that",
        "which",
        "who",
        "whom",
        "whose",
        "what",
        "when",
        "where",
        "while",
        "and",
        "but",
        "or",
        "nor",
        "so",
        "yet",
        "because",
        "as",
        "at",
        "by",
        "from",
        "into",
        "about",
        "onto",
        "upon",
        "over",
        "under",
        "through",
        "during",
        "without",
        "within",
        "before",
        "after",
        "since",
        "until",
        "unless",
        "if",
        "whether",
        "than",
        "like",
        "such",
        "per",
        "via",
        "toward",
        "towards",
        "against",
        "among",
        "around",
        "across",
        "behind",
        "beyond",
        "near",
        "is",
        "are",
        "was",
        "were",
        "be",
        "being",
        "been",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "can",
        "could",
        "will",
        "would",
        "should",
        "may",
        "might",
        "must",
        "my",
        "your",
        "our",
        "their",
        "his",
        "her",
        "its",
        "this",
        "these",
        "those",
        "any",
        "some",
        "every",
        "each",
        "another",
        "other",
        "many",
        "much",
        "few",
        "several",
        "more",
        "most",
        "not",
        "very",
        "just",
        "also",
        "only",
        "even",
        "almost",
        "nearly",
        "really",
    }
)

_ABBREV_TAIL_WORDS: frozenset[str] = frozenset(
    {"mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "eg", "ie", "us", "uk"}
)

_LOWERCASE_JOIN_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "of",
        "to",
        "in",
        "on",
        "at",
        "for",
        "with",
        "by",
        "from",
        "into",
        "about",
        "between",
        "that",
        "which",
        "who",
        "whom",
        "whose",
        "what",
        "when",
        "where",
        "while",
        "because",
        "as",
        "if",
        "than",
        "then",
        "this",
        "these",
        "those",
        "it",
        "its",
        "they",
        "them",
        "their",
        "we",
        "our",
        "you",
        "your",
        "he",
        "his",
        "she",
        "her",
        "is",
        "are",
        "was",
        "were",
        "be",
        "being",
        "been",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "can",
        "could",
        "will",
        "would",
        "should",
        "may",
        "might",
        "must",
        "not",
        "so",
        "through",
        "over",
        "under",
        "after",
        "before",
        "during",
        "without",
        "within",
        "like",
        "such",
        "very",
        "more",
        "most",
        "some",
        "any",
        "each",
        "every",
        "both",
        "just",
        "also",
        "only",
        "even",
        "still",
        "here",
        "there",
        "how",
        "why",
        "all",
        "either",
        "neither",
    }
)

MOCK_DEMO_SEGMENTS: tuple[tuple[int, int, str, str], ...] = (
    (
        0,
        3200,
        "Large language models predict what token is most likely to come next.",
        "大语言模型的核心原理，是预测下一个最可能出现的词元。",
    ),
    (
        3400,
        6900,
        "Every word or subword is mapped into a high-dimensional vector called an embedding.",
        "每个词或子词都会被映射到一个高维向量空间中，称为词嵌入。",
    ),
    (
        7100,
        10800,
        "Attention layers let tokens exchange context so the meaning updates dynamically.",
        "注意力机制让词元之间交换上下文信息，从而动态更新语义理解。",
    ),
    (
        11000,
        14600,
        "Stacking dozens of transformer blocks turns raw text into rich representations.",
        "堆叠数十层 Transformer 模块后，原始文本便转化为丰富的语义表征。",
    ),
)


def mask_api_key(key: str) -> str:
    """Return a non-reversible masked representation of an API key."""
    cleaned = key.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "****"
    return f"{cleaned[:3]}••••{cleaned[-4:]}"


def _norm_word(word: str) -> str:
    return _WORD_NORM_RE.sub("", word).lower()


def compute_reading_ms(zh: str, en: str = "", *, is_final: bool = True) -> int:
    """Compute human-comfortable subtitle reading duration hint in milliseconds.

    - Interim drafts (`is_final=False`) return `0` (rendered in bottom draft bar, not paced).
    - Finalized Chinese cues use `clamp(int(zh_chars * 185 + 1250), 2400, 6200)` (~5.4 CJK chars/s
      plus 1.25s eye-acquisition margin, counting each Latin token as 2 reading units).
    - English-only / pending-translation finals fall back to English word count.
    """
    if not is_final:
        return 0
    zh_clean = (zh or "").strip()
    if zh_clean:
        cjk_and_punct = len(_NON_CJK_STRIP_RE.sub("", zh_clean))
        latin_tokens = len(_LATIN_TOKEN_RE.findall(zh_clean))
        if cjk_and_punct > 0:
            zh_chars = cjk_and_punct + latin_tokens * 2
            return max(2400, min(6200, int(zh_chars * 185 + 1250)))
    en_words = len((en or "").split())
    if en_words > 0:
        return max(2400, min(6200, int(en_words * 310 + 1300)))
    return 2400


def dedupe_boundary_overlap(prev_final_en: str, new_en: str, *, max_overlap_words: int = 6) -> str:
    """Strip exact boundary word repetition caused by VAD tail overlap across forced splits."""
    prev_words = prev_final_en.split()
    curr_words = new_en.split()
    if not prev_words or not curr_words:
        return new_en.strip()

    prev_norm = [_norm_word(w) for w in prev_words]
    curr_norm = [_norm_word(w) for w in curr_words]
    max_k = min(max_overlap_words, len(prev_norm), len(curr_norm))

    for k in range(max_k, 0, -1):
        suffix = prev_norm[-k:]
        prefix = curr_norm[:k]
        if any(not w for w in suffix):
            continue
        if suffix == prefix:
            remaining = curr_words[k:]
            return " ".join(remaining).strip()
    return new_en.strip()


_ELLIPSIS_END_RE = re.compile(r"(?:\.{2,}|…)+[\"'\)\]]*$")


def has_terminal_sentence_punct(text: str) -> bool:
    """Return True if ``text`` ends with genuine sentence-ending punctuation (not ellipsis/abbreviation)."""
    cleaned = text.strip()
    if not cleaned or _ELLIPSIS_END_RE.search(cleaned) or not _SENTENCE_END_RE.search(cleaned):
        return False
    words = cleaned.split()
    if not words:
        return False
    last_norm = _norm_word(words[-1])
    if last_norm in _ABBREV_TAIL_WORDS:
        return False
    return True


def split_into_sentence_units(text: str) -> list[str]:
    """Split an English ASR chunk into sentence units at internal `. ? !` boundaries.

    Preserves abbreviations (`Dr.`, `Mr.`, `e.g.`, `U.S.`) and decimal numbers (`3.14`),
    allowing cross-chunk straddling utterances like:
      `"and their AI assistant. The script has what the person asks"`
    to split cleanly into:
      `["and their AI assistant.", "The script has what the person asks"]`
    so the first part finishes the previous sentence and the second part waits for its completion!
    """
    words = text.split()
    if not words:
        return []
    units: list[str] = []
    buf: list[str] = []
    for idx, tok in enumerate(words):
        buf.append(tok)
        is_last = idx == len(words) - 1
        if not is_last and _SENTENCE_END_RE.search(tok) and not _ELLIPSIS_END_RE.search(tok):
            norm = _norm_word(tok)
            if norm not in _ABBREV_TAIL_WORDS and len(buf) >= 2:
                units.append(" ".join(buf).strip())
                buf = []
    if buf:
        units.append(" ".join(buf).strip())
    return [u for u in units if u]


HARD_DANGLING_TAIL_WORDS: frozenset[str] = frozenset(
    {
        "between",
        "of",
        "the",
        "a",
        "an",
        "to",
        "in",
        "on",
        "for",
        "with",
        "that",
        "which",
        "who",
        "whom",
        "whose",
        "and",
        "but",
        "or",
        "nor",
        "because",
        "if",
        "whether",
        "while",
        "when",
        "where",
        "into",
        "about",
        "from",
        "by",
        "at",
        "as",
        "than",
        "without",
        "within",
        "through",
        "my",
        "your",
        "our",
        "their",
        "his",
        "her",
        "its",
        "this",
        "these",
        "those",
        "is",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "will",
        "would",
        "can",
        "could",
        "should",
        "not",
        "like",
    }
)


def is_hard_dangling_clause(text: str) -> bool:
    """Detect syntactically broken mid-clause endings that MUST micro-hold even in fast mode."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return False
    if _ELLIPSIS_END_RE.search(cleaned) or cleaned.endswith("-"):
        return True
    if has_terminal_sentence_punct(cleaned):
        return False
    words = cleaned.split()
    if len(words) < 3:
        return True
    last_norm = _norm_word(words[-1])
    return last_norm in HARD_DANGLING_TAIL_WORDS


def is_dangling_clause(text: str) -> bool:
    """Detect whether an English ASR chunk ends mid-thought and should wait/merge with the next."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return False
    if _ELLIPSIS_END_RE.search(cleaned):
        return True
    if has_terminal_sentence_punct(cleaned):
        return False
    words = cleaned.split()
    if len(words) < 5:
        return True
    last_norm = _norm_word(words[-1])
    if last_norm in DANGLING_TAIL_WORDS:
        return True
    if _CLAUSE_END_RE.search(cleaned) and len(words) < 12:
        return True
    return False


def stitch_english_clauses(first: str, second: str) -> str:
    """Seamlessly join two consecutive English clauses, deduplicating overlap and fixing case."""
    left = " ".join(first.split()).strip()
    right = " ".join(second.split()).strip()
    if not left:
        return right
    if not right:
        return left

    # Strip trailing Whisper mid-sentence ellipsis ("feeding in what you..." + "have to the machine.")
    if _ELLIPSIS_END_RE.search(left):
        left = re.sub(r"(?:\.{2,}|…)+$", "", left).strip()
        if not left:
            return right

    # Clean forced-split partial-word hyphenation (e.g. "between a per-" + "person and...").
    left_words = left.split()
    right_words = right.split()
    if left_words and right_words and left_words[-1].endswith("-"):
        stub = _norm_word(left_words[-1].rstrip("-"))
        first_right = _norm_word(right_words[0])
        if stub and len(stub) >= 2 and first_right.startswith(stub):
            left_words.pop()
            left = " ".join(left_words).strip()
            if not left:
                return right

    right = dedupe_boundary_overlap(left, right)
    if not right:
        return left

    # When stitching mid-sentence, lowercase Whisper's spurious chunk-initial capitalization
    # for common function words (preserving "I", acronyms like "AI"/"LLM", and proper nouns).
    if not has_terminal_sentence_punct(left):
        right_words = right.split()
        first_tok = right_words[0]
        stripped = first_tok.lstrip("\"'([")
        norm = _norm_word(stripped)
        if (
            norm in _LOWERCASE_JOIN_WORDS
            and len(stripped) >= 1
            and stripped[0].isupper()
            and not (len(stripped) >= 2 and stripped.isupper())
        ):
            lead_len = len(first_tok) - len(stripped)
            right_words[0] = first_tok[:lead_len] + stripped[0].lower() + stripped[1:]
            right = " ".join(right_words)

    return f"{left} {right}".strip()


@dataclass
class _PendingClause:
    start_ms: int
    end_ms: int
    en: str
    asr_ms: int
    device: str
    updated_mono: float
    merged_count: int = 0
    is_micro_hold: bool = False


@dataclass
class _EmittedClause:
    seg_id: int
    start_ms: int
    end_ms: int
    en: str
    has_terminal_punct: bool


@dataclass(frozen=True)
class AggregatedAction:
    """Action emitted by ``SentenceAggregator`` for each finalized ASR utterance."""

    kind: str  # "hold" | "emit_new" | "merge_existing"
    start_ms: int
    end_ms: int
    en: str
    asr_ms: int = 0
    device: str = ""
    merged: bool = False
    target_seg_id: int | None = None


class SentenceAggregator:
    """Two-tier dangling-clause continuation merger that prevents chopped half-sentences.

    - **Tier 1 (Pending Hold)**: If a finalized English chunk ends mid-thought (no `. ? !`
      and ends with a dangling preposition/connector/article like ``between``, ``of``, ``the``,
      ``and``, OR ``< 5`` words, OR short comma clause), hold it briefly and stitch it with
      the immediately following chunk (within ``max_merge_gap_ms = 2200`` ms) so a broken
      half-clause like `"describes a scene between"` NEVER flashes broken Chinese!
    - **Tier 2 (In-Place Retroactive Merge)**: If an already-emitted non-terminal clause is
      immediately followed (within ``2200`` ms) by a short continuation that completes the
      sentence, stitch them IN-PLACE on the existing segment ``id`` (`merged=True`) so the
      overlay refines cleanly without creating two chopped lines!
    - Automatic safety ceilings (`max_pending_duration_ms = 6200`, `max_pending_words = 24`,
      silence flush timeout `1.8s`, and explicit `flush()` on EOF/stop) guarantee zero stuck
      or lost utterances.
    """

    def __init__(
        self,
        *,
        max_merge_gap_ms: int = 2200,
        max_pending_duration_ms: int = 6200,
        max_pending_words: int = 26,
        max_retro_words: int = 32,
        max_retro_duration_ms: int = 10500,
        pending_silence_timeout_s: float = 1.8,
        micro_hold_timeout_s: float = 0.9,
        micro_hold_max_words: int = 14,
    ) -> None:
        self.max_merge_gap_ms = max(500, int(max_merge_gap_ms))
        self.max_pending_duration_ms = max(2500, int(max_pending_duration_ms))
        self.max_pending_words = max(10, int(max_pending_words))
        self.max_retro_words = max(14, int(max_retro_words))
        self.max_retro_duration_ms = max(4000, int(max_retro_duration_ms))
        self.pending_silence_timeout_s = max(0.8, float(pending_silence_timeout_s))
        self.micro_hold_timeout_s = max(0.35, min(1.2, float(micro_hold_timeout_s)))
        self.micro_hold_max_words = max(6, int(micro_hold_max_words))
        self._lock = threading.RLock()
        self._pending: _PendingClause | None = None
        self._last_emitted: _EmittedClause | None = None

    def reset(self) -> None:
        with self._lock:
            self._pending = None
            self._last_emitted = None

    def invalidate_last_emitted(self, seg_id: int | None = None) -> None:
        with self._lock:
            if self._last_emitted is None:
                return
            if seg_id is None or self._last_emitted.seg_id == seg_id:
                self._last_emitted = None

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    @property
    def pending_text(self) -> str:
        with self._lock:
            pend = self._pending
            return pend.en if pend is not None else ""

    @property
    def effective_silence_timeout_s(self) -> float:
        with self._lock:
            pend = self._pending
            if pend is not None and pend.is_micro_hold:
                return min(0.75, self.micro_hold_timeout_s)
            return self.pending_silence_timeout_s

    def is_stale_by_wall_clock(self, now_mono: float | None = None) -> bool:
        with self._lock:
            pend = self._pending
            if pend is None:
                return False
            now = time.monotonic() if now_mono is None else float(now_mono)
            age = now - pend.updated_mono
            if pend.is_micro_hold:
                return age >= self.micro_hold_timeout_s
            return age >= max(2.6, self.pending_silence_timeout_s + 1.0)

    def record_emitted(self, seg_id: int, start_ms: int, end_ms: int, en: str) -> None:
        with self._lock:
            self._last_emitted = _EmittedClause(
                seg_id=seg_id,
                start_ms=start_ms,
                end_ms=end_ms,
                en=en,
                has_terminal_punct=has_terminal_sentence_punct(en),
            )

    def push_final(
        self,
        start_ms: int,
        end_ms: int,
        en: str,
        *,
        asr_ms: int = 0,
        device: str = "",
        forced_split: bool = False,
        allow_pending_hold: bool = True,
        now_mono: float | None = None,
    ) -> list[AggregatedAction]:
        with self._lock:
            return self._push_final_locked(
                start_ms,
                end_ms,
                en,
                asr_ms=asr_ms,
                device=device,
                forced_split=forced_split,
                allow_pending_hold=allow_pending_hold,
                now_mono=now_mono,
            )

    def _push_final_locked(
        self,
        start_ms: int,
        end_ms: int,
        en: str,
        *,
        asr_ms: int = 0,
        device: str = "",
        forced_split: bool = False,
        allow_pending_hold: bool = True,
        now_mono: float | None = None,
    ) -> list[AggregatedAction]:
        cleaned = " ".join(en.split()).strip()
        if not cleaned:
            return []

        now = time.monotonic() if now_mono is None else float(now_mono)
        s_ms = max(0, int(start_ms))
        e_ms = max(s_ms + 200, int(end_ms))

        # Split cross-chunk utterances at internal sentence boundaries (`. ? !`) so a tail
        # completing the previous sentence and a head starting the next sentence never tangle!
        units = split_into_sentence_units(cleaned)
        if len(units) <= 1:
            return self._push_single_unit(
                s_ms,
                e_ms,
                cleaned,
                asr_ms=asr_ms,
                device=device,
                hold_non_terminal=forced_split and allow_pending_hold,
                allow_pending_hold=allow_pending_hold,
                now=now,
            )

        total_words = max(1, sum(len(u.split()) for u in units))
        span = max(200, e_ms - s_ms)
        cursor_words = 0
        actions: list[AggregatedAction] = []
        for idx, unit in enumerate(units):
            u_words = max(1, len(unit.split()))
            u_start = s_ms + int(round(span * (cursor_words / total_words)))
            cursor_words += u_words
            u_end = (
                e_ms
                if idx == len(units) - 1
                else max(u_start + 150, s_ms + int(round(span * (cursor_words / total_words))))
            )
            # In steady mode, hold trailing non-terminal unit after an internal period;
            # in real-time sync mode (allow_pending_hold=False), emit immediately with 0ms hold!
            is_trailing = idx == len(units) - 1
            unit_actions = self._push_single_unit(
                u_start,
                u_end,
                unit,
                asr_ms=asr_ms,
                device=device,
                hold_non_terminal=is_trailing and allow_pending_hold,
                allow_pending_hold=allow_pending_hold,
                now=now,
            )
            actions.extend(unit_actions)
        return actions

    def _push_single_unit(
        self,
        s_ms: int,
        e_ms: int,
        cleaned: str,
        *,
        asr_ms: int,
        device: str,
        hold_non_terminal: bool,
        allow_pending_hold: bool,
        now: float,
    ) -> list[AggregatedAction]:
        actions: list[AggregatedAction] = []

        def should_hold_text(txt: str) -> bool:
            if not allow_pending_hold:
                return False
            return is_dangling_clause(txt) or (
                hold_non_terminal and not has_terminal_sentence_punct(txt)
            )

        # Step 1: Check whether a held dangling clause should stitch with this incoming unit.
        if self._pending is not None:
            pend = self._pending
            gap_ms = s_ms - pend.end_ms
            combined_duration = max(pend.end_ms, e_ms) - pend.start_ms
            stitched = stitch_english_clauses(pend.en, cleaned)
            stitched_words = len(stitched.split())

            if (
                gap_ms <= self.max_merge_gap_ms
                and combined_duration <= self.max_retro_duration_ms
                and stitched_words <= self.max_retro_words
            ):
                self._pending = None
                new_start = pend.start_ms
                new_end = max(pend.end_ms, e_ms)
                if (
                    not pend.is_micro_hold
                    and should_hold_text(stitched)
                    and (new_end - new_start) < self.max_pending_duration_ms
                    and stitched_words < self.max_pending_words
                ):
                    self._pending = _PendingClause(
                        start_ms=new_start,
                        end_ms=new_end,
                        en=stitched,
                        asr_ms=asr_ms,
                        device=device,
                        updated_mono=now,
                        merged_count=pend.merged_count + 1,
                        is_micro_hold=False,
                    )
                    return [
                        AggregatedAction(
                            kind="hold",
                            start_ms=new_start,
                            end_ms=new_end,
                            en=stitched,
                            asr_ms=asr_ms,
                            device=device,
                            merged=True,
                        )
                    ]
                self._last_emitted = None
                return [
                    AggregatedAction(
                        kind="emit_new",
                        start_ms=new_start,
                        end_ms=new_end,
                        en=stitched,
                        asr_ms=asr_ms,
                        device=device,
                        merged=True,
                    )
                ]

            # Gap too wide or combined clause would exceed ceiling -> flush pending first.
            actions.append(
                AggregatedAction(
                    kind="emit_new",
                    start_ms=pend.start_ms,
                    end_ms=pend.end_ms,
                    en=pend.en,
                    asr_ms=pend.asr_ms,
                    device=pend.device,
                    merged=pend.merged_count > 0,
                )
            )
            self._pending = None
            self._last_emitted = None

        # Step 2: Tier 2 in-place merge with immediately preceding non-terminal emitted cue.
        if self._last_emitted is not None and not self._last_emitted.has_terminal_punct:
            prev = self._last_emitted
            gap_ms = s_ms - prev.end_ms
            prev_words = len(prev.en.split())
            curr_words = len(cleaned.split())
            combined_duration = max(prev.end_ms, e_ms) - prev.start_ms
            retro_gap = (
                self.max_merge_gap_ms if allow_pending_hold else min(1600, self.max_merge_gap_ms)
            )
            retro_max_words = (
                self.max_retro_words if allow_pending_hold else min(22, self.max_retro_words)
            )
            retro_ok = prev_words < 8 or curr_words <= 6 or is_dangling_clause(prev.en)
            if (
                gap_ms <= retro_gap
                and combined_duration <= self.max_retro_duration_ms
                and (prev_words + curr_words) <= retro_max_words
                and retro_ok
            ):
                stitched = stitch_english_clauses(prev.en, cleaned)
                if stitched == prev.en:
                    # 100% overlap duplicate of prev.en -> drop cleanly without re-emitting.
                    return actions
                actions.append(
                    AggregatedAction(
                        kind="merge_existing",
                        target_seg_id=prev.seg_id,
                        start_ms=prev.start_ms,
                        end_ms=max(prev.end_ms, e_ms),
                        en=stitched,
                        asr_ms=asr_ms,
                        device=device,
                        merged=True,
                    )
                )
                return actions

        # Step 3: Tier 1 hold — full dangling hold in steady mode, or bounded micro-hold
        # ONLY for hard-dangling tails (<= 900ms, <= 14 words) in fast mode.
        cleaned_words = len(cleaned.split())
        if (
            should_hold_text(cleaned)
            and (e_ms - s_ms) < self.max_pending_duration_ms
            and cleaned_words < self.max_pending_words
        ):
            self._pending = _PendingClause(
                start_ms=s_ms,
                end_ms=e_ms,
                en=cleaned,
                asr_ms=asr_ms,
                device=device,
                updated_mono=now,
                merged_count=0,
                is_micro_hold=False,
            )
            actions.append(
                AggregatedAction(
                    kind="hold",
                    start_ms=s_ms,
                    end_ms=e_ms,
                    en=cleaned,
                    asr_ms=asr_ms,
                    device=device,
                    merged=False,
                )
            )
            return actions

        if (
            not allow_pending_hold
            and is_hard_dangling_clause(cleaned)
            and cleaned_words <= self.micro_hold_max_words
        ):
            self._pending = _PendingClause(
                start_ms=s_ms,
                end_ms=e_ms,
                en=cleaned,
                asr_ms=asr_ms,
                device=device,
                updated_mono=now,
                merged_count=0,
                is_micro_hold=True,
            )
            actions.append(
                AggregatedAction(
                    kind="hold",
                    start_ms=s_ms,
                    end_ms=e_ms,
                    en=cleaned,
                    asr_ms=asr_ms,
                    device=device,
                    merged=False,
                )
            )
            return actions

        self._last_emitted = None
        actions.append(
            AggregatedAction(
                kind="emit_new",
                start_ms=s_ms,
                end_ms=e_ms,
                en=cleaned,
                asr_ms=asr_ms,
                device=device,
                merged=False,
            )
        )
        return actions

    def flush_if_stale(
        self, *, silent_seconds: float = 0.0, now_mono: float | None = None
    ) -> AggregatedAction | None:
        with self._lock:
            pend = self._pending
            if pend is None:
                return None
            now = time.monotonic() if now_mono is None else float(now_mono)
            age = now - pend.updated_mono
            if pend.is_micro_hold:
                if (
                    silent_seconds >= min(0.75, self.micro_hold_timeout_s)
                    or age >= self.micro_hold_timeout_s
                ):
                    return self.flush()
                return None
            if silent_seconds >= self.pending_silence_timeout_s or age >= max(
                2.6, self.pending_silence_timeout_s + 1.0
            ):
                return self.flush()
            return None

    def flush(self) -> AggregatedAction | None:
        """Unconditionally flush any pending dangling clause (on EOF, stop, or long silence)."""
        with self._lock:
            if self._pending is None:
                return None
            pend = self._pending
            self._pending = None
            return AggregatedAction(
                kind="emit_new",
                start_ms=pend.start_ms,
                end_ms=pend.end_ms,
                en=pend.en,
                asr_ms=pend.asr_ms,
                device=pend.device,
                merged=pend.merged_count > 0,
            )


@dataclass(frozen=True)
class AgreementUpdate:
    """Result of feeding a rolling interim hypothesis into LocalAgreement-2."""

    display_text: str
    confirmed_prefix: str
    changed: bool
    flush_clause: str | None = None
    remaining_tail: str = ""


class LocalAgreementTracker:
    """LocalAgreement-2 prefix stabilization with content-matched sentence-aware flushing."""

    def __init__(self) -> None:
        self._prev_words: list[str] = []
        self._confirmed_words: list[str] = []
        self._flushed_words: list[str] = []
        self._last_display: str = ""

    def reset(self) -> None:
        self._prev_words = []
        self._confirmed_words = []
        self._flushed_words = []
        self._last_display = ""

    def _strip_flushed_prefix(self, words: list[str]) -> list[str]:
        """Strip ONLY words that genuinely match already-flushed prefix (never blind index slicing!)."""
        if not self._flushed_words or not words:
            return words
        flushed_norm = [_norm_word(w) for w in self._flushed_words]
        words_norm = [_norm_word(w) for w in words]

        # 1) Exact or near-exact full prefix match from start of hypothesis.
        m = len(flushed_norm)
        if len(words_norm) >= m:
            matches = sum(
                1 for a, b in zip(flushed_norm, words_norm[:m], strict=False) if a and a == b
            )
            if matches >= max(1, int(math.ceil(m * 0.75))):
                return words[m:]

        # 2) Suffix-to-prefix overlap match (e.g. Whisper dropped the first 1-2 overlapped words
        #    on a later decode pass, leaving only the tail of the flushed sentence at index 0).
        max_k = min(len(flushed_norm), len(words_norm))
        for k in range(max_k, 1, -1):
            suffix = flushed_norm[-k:]
            prefix = words_norm[:k]
            if any(not w for w in suffix):
                continue
            if suffix == prefix:
                return words[k:]

        # 3) If Whisper omitted the already-flushed prefix entirely (e.g. prompt shifted),
        #    keep ALL incoming words intact instead of slicing off the next sentence!
        return words

    def update(self, hypothesis: str, *, allow_clause_flush: bool = True) -> AgreementUpdate:
        """Process a rolling interim hypothesis and return stabilized display + optional sentence flush."""
        all_words = hypothesis.split()
        words = self._strip_flushed_prefix(all_words)
        if not words:
            return AgreementUpdate(
                display_text="",
                confirmed_prefix=" ".join(self._confirmed_words),
                changed=False,
            )

        agreed: list[str] = []
        for prev_w, curr_w in zip(self._prev_words, words, strict=False):
            if _norm_word(prev_w) == _norm_word(curr_w) and _norm_word(curr_w):
                agreed.append(curr_w)
            else:
                break

        if len(agreed) > len(self._confirmed_words):
            self._confirmed_words = list(agreed)
        elif agreed:
            for idx in range(min(len(agreed), len(self._confirmed_words))):
                if _norm_word(agreed[idx]) == _norm_word(self._confirmed_words[idx]):
                    self._confirmed_words[idx] = agreed[idx]

        self._prev_words = list(words)

        confirmed_len = len(self._confirmed_words)
        if confirmed_len > 0 and len(words) >= confirmed_len:
            display_words = [*self._confirmed_words, *words[confirmed_len:]]
        else:
            display_words = list(words)

        flush_clause: str | None = None
        remaining_tail = ""

        if allow_clause_flush and confirmed_len >= 4:
            split_idx = -1
            # 1) Prefer genuine sentence-ending punctuation (`. ? !`, ignoring abbreviations).
            for idx in range(confirmed_len - 1, 2, -1):
                candidate = " ".join(self._confirmed_words[: idx + 1])
                if has_terminal_sentence_punct(candidate):
                    if len(words) - (idx + 1) >= 2:
                        split_idx = idx + 1
                        break
            # 2) Only split on comma/semicolon for very long run-on clauses (>= 14 confirmed words,
            #    >= 18 total words, prefix >= 10 words, not ending with a dangling connector).
            if split_idx < 0 and confirmed_len >= 14 and len(words) >= 18:
                for idx in range(confirmed_len - 1, 9, -1):
                    tok = self._confirmed_words[idx]
                    if _CLAUSE_END_RE.search(tok) and _norm_word(tok) not in DANGLING_TAIL_WORDS:
                        if len(words) - (idx + 1) >= 4:
                            split_idx = idx + 1
                            break

            if split_idx > 0:
                flushed_slice = self._confirmed_words[:split_idx]
                flush_clause = " ".join(flushed_slice).strip()
                self._flushed_words.extend(flushed_slice)
                self._confirmed_words = self._confirmed_words[split_idx:]
                self._prev_words = words[split_idx:]
                display_words = list(self._prev_words)
                remaining_tail = " ".join(display_words).strip()

        display_text = " ".join(display_words).strip()
        changed = display_text != self._last_display or flush_clause is not None
        self._last_display = display_text
        return AgreementUpdate(
            display_text=display_text,
            confirmed_prefix=" ".join(self._confirmed_words).strip(),
            changed=changed,
            flush_clause=flush_clause,
            remaining_tail=remaining_tail,
        )

    def finalize(self, final_hypothesis: str) -> str:
        """Consume the final ASR text for the current chunk, stripping any already-flushed prefix."""
        all_words = final_hypothesis.split()
        remaining = self._strip_flushed_prefix(all_words)
        text = " ".join(remaining).strip()
        self.reset()
        return text


@dataclass
class AppSettings:
    """Persisted desktop application settings."""

    asr_model: str = "base.en"
    device_mode: str = "auto"
    translator_mode: str = "free"
    translator_preset: str = "free"
    api_base: str = "https://api.openai.com/v1"
    api_key: str = ""
    api_model: str = "gpt-4o-mini"
    ollama_base: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:4b"
    translation_style: str = "colloquial"
    translation_context_window: int = 5
    two_pass_refine: bool = True
    fallback_to_free: bool = True
    subtitle_punctuation: str = "clean"
    asr_filler_cleanup: bool = True
    chunk_seconds: float = 2.4
    overlay_font_size: int = 22
    overlay_opacity: float = 0.86
    show_english: bool = True
    theme: str = "light"
    overlay_x: int | None = None
    overlay_y: int | None = None
    overlay_width: int = 900
    overlay_locked: bool = False
    overlay_lines: int = 2
    subtitle_mode: str = "fast"
    reading_pace: str = "brisk"
    min_hold_ms: int = 1800
    idle_unload_s: int = 120
    glossary: str = DEFAULT_TECH_GLOSSARY
    hf_mirror: str = "auto"
    vad_aggressiveness: str = "balanced"
    hotkeys_enabled: bool = True
    settings_schema_version: int = SETTINGS_SCHEMA_VERSION

    def to_public_dict(self) -> dict[str, Any]:
        """Return API-safe dict without exposing plaintext ``api_key``."""
        return {
            "asr_model": self.asr_model,
            "device_mode": self.device_mode,
            "translator_mode": self.translator_mode,
            "translator_preset": self.translator_preset,
            "api_base": self.api_base,
            "api_key": "",
            "api_key_set": bool(self.api_key.strip()),
            "api_key_masked": mask_api_key(self.api_key),
            "api_model": self.api_model,
            "ollama_base": self.ollama_base,
            "ollama_model": self.ollama_model,
            "translation_style": self.translation_style,
            "translation_context_window": self.translation_context_window,
            "two_pass_refine": self.two_pass_refine,
            "fallback_to_free": self.fallback_to_free,
            "subtitle_punctuation": self.subtitle_punctuation,
            "asr_filler_cleanup": self.asr_filler_cleanup,
            "chunk_seconds": self.chunk_seconds,
            "overlay_font_size": self.overlay_font_size,
            "overlay_opacity": self.overlay_opacity,
            "show_english": self.show_english,
            "theme": self.theme,
            "overlay_x": self.overlay_x,
            "overlay_y": self.overlay_y,
            "overlay_width": self.overlay_width,
            "overlay_locked": self.overlay_locked,
            "overlay_lines": self.overlay_lines,
            "subtitle_mode": self.subtitle_mode,
            "reading_pace": self.reading_pace,
            "min_hold_ms": self.min_hold_ms,
            "idle_unload_s": self.idle_unload_s,
            "glossary": self.glossary,
            "glossary_items": glossary_to_items(self.glossary),
            "hf_mirror": self.hf_mirror,
            "hf_mirror_enabled": self.hf_mirror == "on",
            "vad_aggressiveness": self.vad_aggressiveness,
            "hotkeys_enabled": self.hotkeys_enabled,
        }

    def to_overlay_event(self) -> dict[str, Any]:
        return {
            "type": "settings",
            "overlay_font_size": self.overlay_font_size,
            "overlay_opacity": self.overlay_opacity,
            "show_english": self.show_english,
            "theme": self.theme,
            "overlay_x": self.overlay_x,
            "overlay_y": self.overlay_y,
            "overlay_width": self.overlay_width,
            "overlay_locked": self.overlay_locked,
            "overlay_lines": self.overlay_lines,
            "subtitle_mode": self.subtitle_mode,
            "reading_pace": self.reading_pace,
            "min_hold_ms": self.min_hold_ms,
            "translation_style": self.translation_style,
            "translation_context_window": self.translation_context_window,
            "two_pass_refine": self.two_pass_refine,
            "fallback_to_free": self.fallback_to_free,
            "subtitle_punctuation": self.subtitle_punctuation,
            "asr_filler_cleanup": self.asr_filler_cleanup,
        }

    def to_translator_config(self) -> TranslatorConfig:
        return TranslatorConfig(
            mode=self.translator_mode,
            api_base=self.api_base,
            api_key=self.api_key,
            api_model=self.api_model,
            ollama_base=self.ollama_base,
            ollama_model=self.ollama_model,
            glossary=self.glossary,
            style=self.translation_style,
            context_window=self.translation_context_window,
            two_pass_refine=self.two_pass_refine,
            fallback_to_free=self.fallback_to_free,
            subtitle_punctuation=self.subtitle_punctuation,
            asr_filler_cleanup=self.asr_filler_cleanup,
            preset=self.translator_preset,
        )


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return round(max(lo, min(hi, num)), 2)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        num_f = float(val)
        if not math.isfinite(num_f):
            return default
        num = int(round(num_f))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, num))


def _parse_optional_coord(val: Any, default: int | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        num_f = float(val)
        if not math.isfinite(num_f):
            return default
        num = int(round(num_f))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(-7680, min(7680, num))


def _parse_hf_mirror(val: Any, default: str) -> str:
    if isinstance(val, bool):
        return "on" if val else "off"
    cleaned = str(val).strip().lower()
    if cleaned in VALID_HF_MIRROR_MODES:
        return cleaned
    if cleaned in {"1", "true", "yes"}:
        return "on"
    if cleaned in {"0", "false", "no"}:
        return "off"
    return default


class SettingsStore:
    """Thread-safe atomic JSON settings store in %LOCALAPPDATA%\\ClipAtlasStudio\\settings.json."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = default_data_dir(data_dir)
        self.path = self.data_dir / "settings.json"
        self._lock = threading.Lock()
        self._settings = self._load_from_disk()

    def _load_from_disk(self) -> AppSettings:
        if not self.path.is_file():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return AppSettings()
        except Exception as exc:
            logger.warning("Could not parse settings.json, using defaults: %s", exc)
            return AppSettings()

        base = AppSettings()
        try:
            schema_ver = int(raw.get("settings_schema_version", 1) or 1)
        except (TypeError, ValueError, OverflowError):
            schema_ver = 1
        migrated = False
        if schema_ver < SETTINGS_SCHEMA_VERSION:
            # Automatically migrate sluggish v0.3.0 defaults to zero-lag live sync defaults
            # while preserving all user customizations (API keys, glossary, theme, overlay coords).
            patched = dict(raw)
            if patched.get("chunk_seconds") in (4.2, 4.0, 3.0):
                patched["chunk_seconds"] = base.chunk_seconds
            if patched.get("subtitle_mode") == "steady":
                patched["subtitle_mode"] = base.subtitle_mode
            if patched.get("reading_pace") == "balanced":
                patched["reading_pace"] = base.reading_pace
            if patched.get("min_hold_ms") == 3200:
                patched["min_hold_ms"] = base.min_hold_ms
            patched["settings_schema_version"] = SETTINGS_SCHEMA_VERSION
            raw = patched
            migrated = True
        merged = self._merge_dict(base, raw)
        if migrated:
            try:
                self._save_locked(merged)
            except Exception:
                pass
        return merged

    def _merge_dict(self, current: AppSettings, updates: dict[str, Any]) -> AppSettings:
        asr_model = str(updates.get("asr_model", current.asr_model)).strip()
        if asr_model not in VALID_ASR_MODELS:
            asr_model = current.asr_model

        device_mode = str(updates.get("device_mode", current.device_mode)).strip().lower()
        if device_mode not in VALID_DEVICE_MODES:
            device_mode = current.device_mode

        translator_mode = (
            str(updates.get("translator_mode", current.translator_mode)).strip().lower()
        )
        if translator_mode not in VALID_TRANSLATOR_MODES:
            translator_mode = current.translator_mode

        translator_preset = (
            str(updates.get("translator_preset", current.translator_preset)).strip().lower()
        )
        if not translator_preset or get_preset_by_id(translator_preset) is None:
            translator_preset = current.translator_preset

        translation_style = (
            str(updates.get("translation_style", current.translation_style)).strip().lower()
        )
        if translation_style not in VALID_TRANSLATION_STYLES:
            translation_style = current.translation_style

        subtitle_punctuation = (
            str(updates.get("subtitle_punctuation", current.subtitle_punctuation)).strip().lower()
        )
        if subtitle_punctuation not in VALID_SUBTITLE_PUNCTUATION:
            subtitle_punctuation = current.subtitle_punctuation

        two_pass_refine = (
            bool(updates["two_pass_refine"])
            if "two_pass_refine" in updates
            else current.two_pass_refine
        )
        fallback_to_free = (
            bool(updates["fallback_to_free"])
            if "fallback_to_free" in updates
            else current.fallback_to_free
        )
        asr_filler_cleanup = (
            bool(updates["asr_filler_cleanup"])
            if "asr_filler_cleanup" in updates
            else current.asr_filler_cleanup
        )

        raw_api_base = updates.get("api_base", updates.get("api_base_url", current.api_base))
        raw_api_model = updates.get("api_model", updates.get("model", current.api_model))

        theme = str(updates.get("theme", current.theme)).strip().lower()
        if theme not in VALID_THEMES:
            theme = current.theme

        subtitle_mode = str(updates.get("subtitle_mode", current.subtitle_mode)).strip().lower()
        if subtitle_mode not in VALID_SUBTITLE_MODES:
            subtitle_mode = current.subtitle_mode

        reading_pace = str(updates.get("reading_pace", current.reading_pace)).strip().lower()
        if reading_pace not in VALID_READING_PACES:
            reading_pace = current.reading_pace

        api_key = current.api_key
        if updates.get("clear_api_key") is True:
            api_key = ""
        elif "api_key" in updates and isinstance(updates["api_key"], str):
            incoming = updates["api_key"].strip()
            if incoming and "••••" not in incoming and incoming != "****":
                api_key = incoming

        show_english = current.show_english
        if "show_english" in updates:
            show_english = bool(updates["show_english"])

        overlay_locked = current.overlay_locked
        if "overlay_locked" in updates:
            overlay_locked = bool(updates["overlay_locked"])

        hotkeys_enabled = current.hotkeys_enabled
        if "hotkeys_enabled" in updates:
            hotkeys_enabled = bool(updates["hotkeys_enabled"])

        overlay_x = current.overlay_x
        if "overlay_x" in updates:
            overlay_x = _parse_optional_coord(updates["overlay_x"], current.overlay_x)

        overlay_y = current.overlay_y
        if "overlay_y" in updates:
            overlay_y = _parse_optional_coord(updates["overlay_y"], current.overlay_y)

        glossary = current.glossary
        if "glossary" in updates:
            raw_g = updates["glossary"]
            if isinstance(raw_g, str):
                glossary = raw_g.strip()[:8000]
            elif isinstance(raw_g, (list, dict)):
                glossary = format_glossary_text(parse_glossary(raw_g))[:8000]
        elif "glossary_items" in updates and isinstance(updates["glossary_items"], list):
            glossary = format_glossary_text(parse_glossary(updates["glossary_items"]))[:8000]

        hf_mirror = current.hf_mirror
        if "hf_mirror" in updates:
            hf_mirror = _parse_hf_mirror(updates["hf_mirror"], current.hf_mirror)
        elif "hf_mirror_enabled" in updates:
            hf_mirror = "on" if bool(updates["hf_mirror_enabled"]) else "auto"

        vad_aggr = (
            str(updates.get("vad_aggressiveness", current.vad_aggressiveness)).strip().lower()
        )
        if vad_aggr not in VALID_VAD_AGGRESSIVENESS:
            vad_aggr = current.vad_aggressiveness

        return AppSettings(
            asr_model=asr_model,
            device_mode=device_mode,
            translator_mode=translator_mode,
            translator_preset=translator_preset,
            api_base=str(raw_api_base).strip() or current.api_base,
            api_key=api_key,
            api_model=str(raw_api_model).strip() or current.api_model,
            ollama_base=(
                str(updates.get("ollama_base", current.ollama_base)).strip() or current.ollama_base
            ),
            ollama_model=(
                str(updates.get("ollama_model", current.ollama_model)).strip()
                or current.ollama_model
            ),
            translation_style=translation_style,
            translation_context_window=_clamp_int(
                updates.get("translation_context_window", current.translation_context_window),
                current.translation_context_window,
                0,
                8,
            ),
            two_pass_refine=two_pass_refine,
            fallback_to_free=fallback_to_free,
            subtitle_punctuation=subtitle_punctuation,
            asr_filler_cleanup=asr_filler_cleanup,
            chunk_seconds=_clamp_float(
                updates.get("chunk_seconds", current.chunk_seconds), current.chunk_seconds, 1.5, 6.5
            ),
            overlay_font_size=_clamp_int(
                updates.get("overlay_font_size", current.overlay_font_size),
                current.overlay_font_size,
                14,
                40,
            ),
            overlay_opacity=_clamp_float(
                updates.get("overlay_opacity", current.overlay_opacity),
                current.overlay_opacity,
                0.3,
                1.0,
            ),
            show_english=show_english,
            theme=theme,
            overlay_x=overlay_x,
            overlay_y=overlay_y,
            overlay_width=_clamp_int(
                updates.get("overlay_width", current.overlay_width),
                current.overlay_width,
                480,
                1600,
            ),
            overlay_locked=overlay_locked,
            overlay_lines=_clamp_int(
                updates.get("overlay_lines", current.overlay_lines),
                current.overlay_lines,
                1,
                3,
            ),
            subtitle_mode=subtitle_mode,
            reading_pace=reading_pace,
            min_hold_ms=_clamp_int(
                updates.get("min_hold_ms", current.min_hold_ms),
                current.min_hold_ms,
                1500,
                6500,
            ),
            idle_unload_s=_clamp_int(
                updates.get("idle_unload_s", current.idle_unload_s),
                current.idle_unload_s,
                0,
                1800,
            ),
            glossary=glossary,
            hf_mirror=hf_mirror,
            vad_aggressiveness=vad_aggr,
            hotkeys_enabled=hotkeys_enabled,
            settings_schema_version=SETTINGS_SCHEMA_VERSION,
        )

    def get(self) -> AppSettings:
        with self._lock:
            return AppSettings(**asdict(self._settings))

    def update(self, patch: dict[str, Any]) -> AppSettings:
        with self._lock:
            merged = self._merge_dict(self._settings, patch)
            self._settings = merged
            self._save_locked(merged)
            return AppSettings(**asdict(merged))

    def _save_locked(self, settings: AppSettings) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(asdict(settings), ensure_ascii=False, indent=2),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp_path, self.path)


class SSEBroadcaster:
    """Thread-safe Server-Sent Events pub/sub fan-out with priority dropping for meter telemetry."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._meter_drop_watermark = max(16, int(max_queue_size * 0.4))
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any] | None]] = set()

    def subscribe(self) -> queue.Queue[dict[str, Any] | None]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        is_meter = event.get("type") in {"meter", "audio_level"}
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            if is_meter and q.qsize() >= self._meter_drop_watermark:
                # Never allow high-frequency meter ticks to evict subtitles or status events!
                continue
            try:
                q.put_nowait(event)
            except queue.Full:
                if is_meter:
                    continue
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except queue.Empty:
                    pass

    def close_all(self) -> None:
        """Wake and signal all active SSE streams to terminate immediately on shutdown."""
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except queue.Empty:
                    pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


@dataclass(frozen=True)
class LiveSegment:
    """A single EN->ZH bilingual live subtitle record."""

    id: int
    start_ms: int
    end_ms: int
    en: str
    zh: str
    is_final: bool
    latency_ms: int
    asr_ms: int = 0
    translate_ms: int = 0
    starred: bool = False
    edited: bool = False
    device: str = ""
    provider: str = ""
    translating: bool = False
    translation_error: str = ""
    reading_ms: int = 0
    is_draft_only: bool = False
    merged: bool = False
    refined: bool = False
    translation_style: str = ""

    def _effective_reading_ms(self) -> int:
        if not self.is_final:
            return 0
        if self.reading_ms > 0:
            return int(self.reading_ms)
        return compute_reading_ms(self.zh, self.en, is_final=True)

    def to_event(self, *, event_type: str = "subtitle") -> dict[str, Any]:
        return {
            "type": event_type,
            "id": self.id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "en": self.en,
            "zh": self.zh,
            "is_final": self.is_final,
            "translating": self.translating,
            "is_draft_only": self.is_draft_only,
            "merged": self.merged,
            "refined": self.refined,
            "reading_ms": self._effective_reading_ms(),
            "latency_ms": self.latency_ms,
            "asr_ms": self.asr_ms,
            "translate_ms": self.translate_ms,
            "starred": self.starred,
            "edited": self.edited,
            "device": self.device,
            "provider": self.provider,
            "translation_provider": self.provider,
            "translation_style": self.translation_style,
            "translation_error": self.translation_error,
        }

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "en": self.en,
            "zh": self.zh,
            "is_final": self.is_final,
            "translating": self.translating,
            "is_draft_only": self.is_draft_only,
            "merged": self.merged,
            "refined": self.refined,
            "reading_ms": self._effective_reading_ms(),
            "latency_ms": self.latency_ms,
            "asr_ms": self.asr_ms,
            "translate_ms": self.translate_ms,
            "starred": self.starred,
            "edited": self.edited,
            "device": self.device,
            "provider": self.provider,
            "translation_provider": self.provider,
            "translation_style": self.translation_style,
            "translation_error": self.translation_error,
        }


@dataclass(frozen=True)
class _TranslationJob:
    session_token: int
    seg_id: int
    start_ms: int
    end_ms: int
    en: str
    is_final: bool
    asr_ms: int
    device: str


@dataclass(frozen=True)
class _RefinementJob:
    session_token: int
    seg_id: int
    en: str
    en_hash: str
    draft_zh: str
    asr_ms: int
    device: str


@dataclass(frozen=True)
class _EOFMarker:
    session_token: int


@dataclass(frozen=True)
class _FlushPendingMarker:
    session_token: int
    silent_seconds: float


class _MockStreamSource:
    """Deterministic bilingual stream source with simulated meter pulses for offline UI/E2E tests."""

    def __init__(
        self,
        *,
        on_segment: Any,
        on_meter: Any,
        on_done: Any,
        interval_ms: int = 250,
        subtitle_mode: str = "steady",
    ) -> None:
        self._on_segment = on_segment
        self._on_meter = on_meter
        self._on_done = on_done
        self._interval_s = max(0.05, min(3.0, interval_ms / 1000.0))
        self._subtitle_mode = subtitle_mode
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="mock-live-stream", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        steady = self._subtitle_mode != "fast"
        for idx, (start_ms, end_ms, en, zh) in enumerate(MOCK_DEMO_SEGMENTS):
            if self._stop_event.is_set():
                return
            self._on_meter(
                AudioMeterFrame(
                    rms=0.14 + (idx % 3) * 0.05,
                    peak=0.38 + (idx % 3) * 0.1,
                    speaking=True,
                    silent_seconds=0.0,
                )
            )
            draft_en = " ".join(en.split()[: max(3, len(en.split()) // 2)]) + "..."
            draft_zh = "" if steady else (zh[: max(6, len(zh) // 2)] + "...")
            self._on_segment(
                start_ms,
                start_ms + (end_ms - start_ms) // 2,
                draft_en,
                draft_zh,
                False,
                45,
                25,
                0 if steady else 20,
                "mock",
                "mock",
                steady,
            )
            if self._stop_event.wait(timeout=self._interval_s * 0.6):
                return
            self._on_meter(AudioMeterFrame(rms=0.22, peak=0.52, speaking=True, silent_seconds=0.0))
            self._on_segment(start_ms, end_ms, en, zh, True, 115, 60, 55, "mock", "mock", False)
            if self._stop_event.wait(timeout=self._interval_s):
                return
        if not self._stop_event.is_set():
            self._on_meter(
                AudioMeterFrame(rms=0.001, peak=0.002, speaking=False, silent_seconds=0.5)
            )
            self._on_done()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=2.0)
        self._thread = None


class LivePipelineController:
    """Orchestrates Audio Capture -> Hybrid Silero VAD + Meter -> Faster-Whisper ASR
    -> LocalAgreement-2 -> SentenceAggregator -> Steady/Fast Async Translator -> SSE,
    plus idle model auto-unload and live RSS telemetry.
    """

    def __init__(
        self,
        *,
        settings_store: SettingsStore,
        broadcaster: SSEBroadcaster,
        asr_engine: FasterWhisperASR | None = None,
        translator: SubtitleTranslator | None = None,
    ) -> None:
        self.settings_store = settings_store
        self.broadcaster = broadcaster
        initial = settings_store.get()
        self.asr = asr_engine or FasterWhisperASR(
            model_name=initial.asr_model,
            device_mode=initial.device_mode,
            hf_mirror=initial.hf_mirror,
            cache_dir=settings_store.data_dir / "models",
        )
        self.translator = translator or SubtitleTranslator(config=initial.to_translator_config())
        # Use stateful Silero VAD automatically on real FasterWhisperASR sessions
        # (offline unit tests injecting a stub model_factory use synthetic sine waves -> energy VAD).
        self._vad = AdaptiveVADChunker(
            max_chunk_s=initial.chunk_seconds,
            use_silero=self.asr.uses_real_model,
            vad_aggressiveness=initial.vad_aggressiveness,
            on_meter=self._on_meter_frame,
        )
        self._agreement = LocalAgreementTracker()
        self._aggregator = SentenceAggregator()

        self._lock = threading.RLock()
        self._running = False
        self._stage = "idle"
        self._message = "就绪"
        self._source_mode = "loopback"
        self._subtitle_mode = initial.subtitle_mode
        self._idle_unload_s = initial.idle_unload_s
        self._active_device_id: str | None = None
        self._media_path: Path | None = None
        self._segments: list[LiveSegment] = []
        self._ordered_context: dict[int, tuple[str, str]] = {}
        self._pass2_pending_ids: set[int] = set()
        self._latest_subtitle: LiveSegment | None = None
        self._next_id = 1
        self._last_final_en = ""
        self._chunk_start_ms = -1
        self._chunk_prompt: str | None = None
        self._last_latency_ms = 0
        self._last_translation_error = ""
        self._last_meter_emit = 0.0
        self._last_draft_translate_ts = 0.0
        self._last_silence_flush_ts = 0.0

        self._idle_timer: threading.Timer | None = None
        self._asr_queue: queue.Queue[AudioSegment | _EOFMarker | _FlushPendingMarker | None] = (
            queue.Queue(maxsize=64)
        )
        self._translate_queue: queue.Queue[_TranslationJob | _EOFMarker | None] = queue.Queue(
            maxsize=128
        )
        self._refine_queue: queue.Queue[_RefinementJob | _EOFMarker | None] = queue.Queue(
            maxsize=128
        )
        self._vad_lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._asr_thread: threading.Thread | None = None
        self._translate_thread: threading.Thread | None = None
        self._refine_thread: threading.Thread | None = None
        self._preload_lock = threading.Lock()
        self._preloading_models: set[str] = set()
        self._source: WasapiLoopbackCapture | MediaFileAudioSource | _MockStreamSource | None = None
        self._session_token = 0

    @property
    def last_latency_ms(self) -> int:
        with self._lock:
            return self._last_latency_ms

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def runtime_telemetry(self) -> dict[str, Any]:
        with self._lock:
            return {
                "asr_device_active": self.asr.active_device,
                "active_asr_device": self.asr.active_device,
                "asr_device_label": self.asr.active_device_label,
                "asr_model_loaded": self.asr.is_loaded,
                "last_latency_ms": self._last_latency_ms,
                "translation_error": self._last_translation_error,
                "memory_rss_mb": get_process_memory_rss_mb(),
                "idle_unload_s": self._idle_unload_s,
            }

    def _cancel_idle_timer_locked(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _arm_idle_timer(self) -> None:
        with self._lock:
            self._cancel_idle_timer_locked()
            delay = int(self._idle_unload_s)
            if self._running or delay <= 0 or not self.asr.is_loaded:
                return
            token = self._session_token
            timer = threading.Timer(float(delay), self._on_idle_unload_fired, args=(token,))
            timer.daemon = True
            self._idle_timer = timer
            timer.start()

    def _on_idle_unload_fired(self, expected_token: int) -> None:
        with self._lock:
            if self._running or self._session_token != expected_token:
                return
            self._idle_timer = None
            if not self.asr.is_loaded:
                return
        unloaded = self.asr.unload()
        if unloaded:
            trim_process_working_set()
            logger.info(
                "Auto-unloaded idle ASR model; RSS is now %.1f MB", get_process_memory_rss_mb()
            )
            self._set_status(stage="idle", message="空闲超时，已自动释放语音模型内存")

    def release_memory(self) -> dict[str, Any]:
        """Manually unload the ASR model & trim process working set when idle."""
        with self._lock:
            if self._running:
                return {
                    "ok": False,
                    "status_code": 409,
                    "error": "实时翻译正在运行中，请先停止翻译后再释放模型内存。",
                    "asr_model_loaded": self.asr.is_loaded,
                    "memory_rss_mb": get_process_memory_rss_mb(),
                }
            self._cancel_idle_timer_locked()

        before_mb = get_process_memory_rss_mb()
        unloaded = self.asr.unload()
        trim_process_working_set()
        after_mb = get_process_memory_rss_mb()
        freed_mb = round(max(0.0, before_mb - after_mb), 1)

        msg = (
            f"已卸载语音模型并释放内存（当前占用 {after_mb:.1f} MB）"
            if unloaded
            else f"当前未加载语音模型，已完成内存整理（当前占用 {after_mb:.1f} MB）"
        )
        self._set_status(stage="idle", message=msg)
        return {
            "ok": True,
            "unloaded": unloaded,
            "memory_before_mb": before_mb,
            "memory_after_mb": after_mb,
            "freed_mb": freed_mb,
            "memory_rss_mb": after_mb,
            "asr_model_loaded": self.asr.is_loaded,
            "message": msg,
        }

    def apply_settings(self, settings: AppSettings) -> None:
        """Apply updated settings live and broadcast overlay changes via SSE."""
        self.asr.configure(
            model_name=settings.asr_model,
            device_mode=settings.device_mode,
            hf_mirror=settings.hf_mirror,
        )
        self.translator.update_config(settings.to_translator_config())
        with self._lock:
            self._subtitle_mode = settings.subtitle_mode
            self._idle_unload_s = settings.idle_unload_s
            is_idle = not self._running
        with self._vad_lock:
            self._vad.set_max_chunk_seconds(settings.chunk_seconds)
            self._vad.set_aggressiveness(settings.vad_aggressiveness)
        if is_idle:
            self._arm_idle_timer()
        self.broadcaster.publish(settings.to_overlay_event())

    def current_status_event(self) -> dict[str, Any]:
        gpu = detect_gpu_info()
        with self._lock:
            return {
                "type": "status",
                "running": self._running,
                "stage": self._stage,
                "message": self._message,
                "source_mode": self._source_mode,
                "active_device": self.asr.active_device,
                "active_device_label": self.asr.active_device_label,
                "asr_model_loaded": self.asr.is_loaded,
                "memory_rss_mb": get_process_memory_rss_mb(),
                "cuda_ready": gpu.cuda_ready,
                "last_latency_ms": self._last_latency_ms,
                "translation_error": self._last_translation_error,
            }

    def latest_subtitle_event(self) -> dict[str, Any] | None:
        with self._lock:
            return self._latest_subtitle.to_event() if self._latest_subtitle is not None else None

    def _set_status(self, *, running: bool | None = None, stage: str, message: str) -> None:
        gpu = detect_gpu_info()
        with self._lock:
            if running is not None:
                self._running = running
            self._stage = stage
            self._message = message
            evt = {
                "type": "status",
                "running": self._running,
                "stage": self._stage,
                "message": self._message,
                "source_mode": self._source_mode,
                "active_device": self.asr.active_device,
                "active_device_label": self.asr.active_device_label,
                "asr_model_loaded": self.asr.is_loaded,
                "memory_rss_mb": get_process_memory_rss_mb(),
                "cuda_ready": gpu.cuda_ready,
                "last_latency_ms": self._last_latency_ms,
                "translation_error": self._last_translation_error,
            }
        self.broadcaster.publish(evt)

    def _on_meter_frame(self, meter: AudioMeterFrame) -> None:
        with self._lock:
            if not self._running:
                return
            token = self._session_token
        now = time.monotonic()

        # If speaker pauses (or micro-hold exceeds 900ms wall clock) while a dangling clause
        # is waiting in SentenceAggregator, enqueue a thread-safe flush marker promptly!
        if (
            self._aggregator.has_pending
            and (
                meter.silent_seconds >= self._aggregator.effective_silence_timeout_s
                or self._aggregator.is_stale_by_wall_clock(now)
            )
            and (now - self._last_silence_flush_ts) >= 0.35
        ):
            self._last_silence_flush_ts = now
            try:
                self._asr_queue.put_nowait(
                    _FlushPendingMarker(session_token=token, silent_seconds=meter.silent_seconds)
                )
            except queue.Full:
                pass

        if (now - self._last_meter_emit) < 0.085:
            return
        self._last_meter_emit = now
        self.broadcaster.publish(meter.to_event(event_type="meter"))

    def get_history(self) -> dict[str, Any]:
        with self._lock:
            starred_count = sum(1 for seg in self._segments if seg.starred)
            return {
                "ok": True,
                "running": self._running,
                "stage": self._stage,
                "message": self._message,
                "source_mode": self._source_mode,
                "media_path": str(self._media_path) if self._media_path is not None else None,
                "active_device": self.asr.active_device,
                "active_device_label": self.asr.active_device_label,
                "asr_model_loaded": self.asr.is_loaded,
                "memory_rss_mb": get_process_memory_rss_mb(),
                "last_latency_ms": self._last_latency_ms,
                "starred_count": starred_count,
                "segments": [seg.to_record() for seg in self._segments],
            }

    def get_segments_snapshot(self) -> tuple[list[LiveSegment], Path | None]:
        with self._lock:
            return list(self._segments), self._media_path

    def clear(self) -> int:
        with self._lock:
            self._segments.clear()
            self._ordered_context.clear()
            self._pass2_pending_ids.clear()
            self._latest_subtitle = None
            self._next_id = 1
            self._last_final_en = ""
            self._last_translation_error = ""
            self._agreement.reset()
            self._aggregator.reset()
        self.translator.clear_context()
        self.broadcaster.publish({"type": "clear"})
        return 0

    def _record_ordered_context_locked(self, seg_id: int, en: str, zh: str) -> None:
        """Record or update bilingual context strictly keyed by ``seg_id`` (deduplicated & ordered)."""
        if not en or not zh:
            return
        self._ordered_context[seg_id] = (en, zh)
        if len(self._ordered_context) > 32:
            for old_id in sorted(self._ordered_context.keys())[:-32]:
                self._ordered_context.pop(old_id, None)
        ordered_pairs = [
            self._ordered_context[k] for k in sorted(self._ordered_context.keys())[-8:]
        ]
        self.translator.set_context_entries(ordered_pairs)

    def _get_context_before_locked(self, seg_id: int, max_items: int) -> list[tuple[str, str]]:
        """Return up to ``max_items`` ordered ``(en, zh)`` pairs strictly preceding ``seg_id``."""
        if max_items <= 0 or not self._ordered_context:
            return []
        prior_ids = [k for k in sorted(self._ordered_context.keys()) if k < seg_id]
        return [self._ordered_context[k] for k in prior_ids[-max_items:]]

    def mutate_segment(
        self,
        seg_id: int,
        *,
        starred: bool | None = None,
        toggle_star: bool = False,
        en: str | None = None,
        zh: str | None = None,
    ) -> dict[str, Any]:
        """Update ``starred`` and/or inline-edited ``en``/``zh`` on a recorded cue."""
        with self._lock:
            for idx, seg in enumerate(self._segments):
                if seg.id == seg_id:
                    new_starred = (
                        (not seg.starred)
                        if toggle_star
                        else (seg.starred if starred is None else bool(starred))
                    )
                    text_edited = en is not None or zh is not None
                    new_en = seg.en if en is None else " ".join(str(en).split()).strip()
                    new_zh = seg.zh if zh is None else " ".join(str(zh).split()).strip()
                    updated = LiveSegment(
                        id=seg.id,
                        start_ms=seg.start_ms,
                        end_ms=seg.end_ms,
                        en=new_en,
                        zh=new_zh,
                        is_final=seg.is_final,
                        latency_ms=seg.latency_ms,
                        asr_ms=seg.asr_ms,
                        translate_ms=seg.translate_ms,
                        starred=new_starred,
                        edited=seg.edited or text_edited,
                        device=seg.device,
                        provider=seg.provider,
                        translating=False if text_edited else seg.translating,
                        translation_error="" if text_edited else seg.translation_error,
                        reading_ms=compute_reading_ms(new_zh, new_en, is_final=seg.is_final),
                        is_draft_only=seg.is_draft_only,
                        merged=seg.merged,
                        refined=seg.refined,
                        translation_style=seg.translation_style,
                    )
                    self._segments[idx] = updated
                    if text_edited:
                        self._aggregator.invalidate_last_emitted(seg_id)
                        self._pass2_pending_ids.discard(seg_id)
                        if new_en and new_zh:
                            self._record_ordered_context_locked(seg_id, new_en, new_zh)
                    if self._latest_subtitle is not None and self._latest_subtitle.id == seg_id:
                        self._latest_subtitle = updated
                    evt = updated.to_event(event_type="subtitle_update")
                    rec = updated.to_record()
                    break
            else:
                raise ValueError(f"未找到字幕条目 id={seg_id}")
        self.broadcaster.publish(evt)
        return {"ok": True, "segment": rec}

    def star_segment(self, seg_id: int, starred: bool | None = None) -> dict[str, Any]:
        return self.mutate_segment(seg_id, starred=starred, toggle_star=(starred is None))

    def edit_segment(
        self, seg_id: int, *, en: str | None = None, zh: str | None = None
    ) -> dict[str, Any]:
        if en is None and zh is None:
            raise ValueError("请提供要修改的英文 (en) 或中文 (zh) 内容。")
        return self.mutate_segment(seg_id, en=en, zh=zh)

    def preload_model(self, model_name: str) -> dict[str, Any]:
        """Trigger background download of a Whisper model with SSE ``model_progress`` events."""
        target = (model_name or "").strip()
        if target not in VALID_ASR_MODELS:
            raise ValueError(f"不支持的模型名称：{model_name}")
        if is_model_cached(target, cache_dir=self.asr.cache_dir):
            self.broadcaster.publish(
                {
                    "type": "model_progress",
                    "model": target,
                    "stage": "ready",
                    "message": f"语音模型 {target} 已缓存在本地，可直接使用",
                }
            )
            return {"ok": True, "model": target, "status": "ready"}

        with self._preload_lock:
            if target in self._preloading_models:
                return {"ok": True, "model": target, "status": "downloading"}
            self._preloading_models.add(target)

        def _bg_download() -> None:
            try:
                self.asr.download_model_files(
                    target,
                    on_stage=lambda _stage, msg: self.broadcaster.publish(
                        {
                            "type": "model_progress",
                            "model": target,
                            "stage": "downloading",
                            "message": msg,
                        }
                    ),
                )
                self.broadcaster.publish(
                    {
                        "type": "model_progress",
                        "model": target,
                        "stage": "ready",
                        "message": f"语音模型 {target} 下载完成",
                    }
                )
            except Exception as exc:
                self.broadcaster.publish(
                    {
                        "type": "model_progress",
                        "model": target,
                        "stage": "error",
                        "message": f"模型 {target} 下载失败：{exc}",
                    }
                )
            finally:
                with self._preload_lock:
                    self._preloading_models.discard(target)

        threading.Thread(target=_bg_download, name=f"preload-model-{target}", daemon=True).start()
        return {"ok": True, "model": target, "status": "downloading"}

    def _emit_segment_direct(
        self,
        start_ms: int,
        end_ms: int,
        en: str,
        zh: str,
        is_final: bool,
        latency_ms: int,
        asr_ms: int = 0,
        translate_ms: int = 0,
        device: str = "",
        provider: str = "",
        is_draft_only: bool = False,
    ) -> LiveSegment:
        with self._lock:
            seg_id = self._next_id
            seg = LiveSegment(
                id=seg_id,
                start_ms=max(0, int(start_ms)),
                end_ms=max(int(start_ms) + 200, int(end_ms)),
                en=en,
                zh=zh,
                is_final=is_final,
                latency_ms=max(0, int(latency_ms)),
                asr_ms=max(0, int(asr_ms)),
                translate_ms=max(0, int(translate_ms)),
                device=device,
                provider=provider,
                translating=False,
                reading_ms=compute_reading_ms(zh, en, is_final=is_final),
                is_draft_only=bool(is_draft_only) and not is_final,
                merged=False,
            )
            self._latest_subtitle = seg
            self._last_latency_ms = seg.latency_ms
            if is_final:
                self._segments.append(seg)
                self._next_id += 1
                self._last_final_en = en
        self.broadcaster.publish(seg.to_event())
        return seg

    def _emit_interim_draft(
        self,
        *,
        session_token: int,
        start_ms: int,
        end_ms: int,
        en: str,
        asr_ms: int,
        device: str,
    ) -> None:
        """Emit a non-final live ASR draft respecting ``steady`` vs ``fast`` anti-flicker mode."""
        cfg = self.translator.config
        is_passthrough = cfg.mode == "passthrough"

        steady_evt: dict[str, Any] | None = None
        with self._lock:
            if session_token != self._session_token:
                return
            steady_mode = self._subtitle_mode != "fast"
            seg_id = self._next_id

            if steady_mode or is_passthrough:
                seg = LiveSegment(
                    id=seg_id,
                    start_ms=max(0, int(start_ms)),
                    end_ms=max(int(start_ms) + 200, int(end_ms)),
                    en=en,
                    zh="",
                    is_final=False,
                    latency_ms=max(0, int(asr_ms)),
                    asr_ms=max(0, int(asr_ms)),
                    translate_ms=0,
                    device=device,
                    provider="passthrough" if is_passthrough else "",
                    translating=False,
                    reading_ms=0,
                    is_draft_only=True,
                    merged=False,
                )
                self._latest_subtitle = seg
                steady_evt = seg.to_event()
            else:
                # Fast/Live-Sync mode: throttle interim ZH draft translations cleanly (>= 0.65s)
                # and skip 1–2 word incomplete bursts (e.g. "Bye." / "And their") so drafts stay
                # clean, accurate, and never burn an HTTP slot on partial syllables!
                now = time.monotonic()
                word_count = len(en.split())
                should_translate = (
                    word_count >= 3
                    and (now - self._last_draft_translate_ts) >= _FAST_DRAFT_MIN_INTERVAL_S
                )
                provisional_zh = ""
                if (
                    word_count >= 3
                    and self._latest_subtitle is not None
                    and self._latest_subtitle.id == seg_id
                    and not self._latest_subtitle.is_final
                ):
                    provisional_zh = self._latest_subtitle.zh

                seg = LiveSegment(
                    id=seg_id,
                    start_ms=max(0, int(start_ms)),
                    end_ms=max(int(start_ms) + 200, int(end_ms)),
                    en=en,
                    zh=provisional_zh,
                    is_final=False,
                    latency_ms=max(0, int(asr_ms)),
                    asr_ms=max(0, int(asr_ms)),
                    translate_ms=0,
                    device=device,
                    provider="",
                    translating=should_translate,
                    reading_ms=0,
                    is_draft_only=not should_translate and not provisional_zh,
                    merged=False,
                )
                self._latest_subtitle = seg
                if should_translate:
                    self._last_draft_translate_ts = now

        if steady_evt is not None:
            self.broadcaster.publish(steady_evt)
            return

        self.broadcaster.publish(seg.to_event())
        if should_translate:
            self._enqueue_translation_job(
                _TranslationJob(
                    session_token=session_token,
                    seg_id=seg_id,
                    start_ms=seg.start_ms,
                    end_ms=seg.end_ms,
                    en=en,
                    is_final=False,
                    asr_ms=asr_ms,
                    device=device,
                )
            )

    def _record_final_and_queue_translation(
        self,
        *,
        session_token: int,
        start_ms: int,
        end_ms: int,
        en: str,
        asr_ms: int,
        device: str,
        merged: bool = False,
        replace_seg_id: int | None = None,
    ) -> int:
        """Store or in-place merge a cohesive finalized subtitle, then dispatch async translation."""
        cfg = self.translator.config
        is_passthrough = cfg.mode == "passthrough"

        with self._lock:
            if replace_seg_id is not None:
                for idx in range(len(self._segments) - 1, -1, -1):
                    existing = self._segments[idx]
                    if existing.id == replace_seg_id:
                        if existing.edited:
                            replace_seg_id = None
                            break
                        seg = LiveSegment(
                            id=existing.id,
                            start_ms=existing.start_ms,
                            end_ms=max(existing.end_ms, int(end_ms)),
                            en=en,
                            zh=existing.zh if not is_passthrough else "",
                            is_final=True,
                            latency_ms=max(0, int(asr_ms)),
                            asr_ms=max(0, int(asr_ms)),
                            translate_ms=0,
                            starred=existing.starred,
                            edited=existing.edited,
                            device=device,
                            provider="passthrough" if is_passthrough else existing.provider,
                            translating=not is_passthrough,
                            reading_ms=compute_reading_ms(
                                existing.zh if not is_passthrough else "", en, is_final=True
                            ),
                            is_draft_only=False,
                            merged=True,
                        )
                        self._segments[idx] = seg
                        self._latest_subtitle = seg
                        self._last_final_en = en
                        if is_passthrough:
                            self._last_latency_ms = seg.latency_ms
                        seg_id = seg.id
                        break
                else:
                    replace_seg_id = None

            if replace_seg_id is None:
                seg_id = self._next_id
                seg = LiveSegment(
                    id=seg_id,
                    start_ms=max(0, int(start_ms)),
                    end_ms=max(int(start_ms) + 200, int(end_ms)),
                    en=en,
                    zh="",
                    is_final=True,
                    latency_ms=max(0, int(asr_ms)),
                    asr_ms=max(0, int(asr_ms)),
                    translate_ms=0,
                    device=device,
                    provider="passthrough" if is_passthrough else "",
                    translating=not is_passthrough,
                    reading_ms=compute_reading_ms("", en, is_final=True),
                    is_draft_only=False,
                    merged=merged,
                )
                self._latest_subtitle = seg
                self._segments.append(seg)
                self._next_id += 1
                self._last_final_en = en
                if is_passthrough:
                    self._last_latency_ms = seg.latency_ms

            if not is_passthrough and cfg.mode in ("openai", "ollama") and cfg.two_pass_refine:
                self._pass2_pending_ids.add(seg_id)

        self.broadcaster.publish(seg.to_event())
        if not is_passthrough:
            self._enqueue_translation_job(
                _TranslationJob(
                    session_token=session_token,
                    seg_id=seg_id,
                    start_ms=seg.start_ms,
                    end_ms=seg.end_ms,
                    en=en,
                    is_final=True,
                    asr_ms=asr_ms,
                    device=device,
                )
            )
        return seg_id

    def _apply_aggregated_action(self, session_token: int, action: AggregatedAction) -> None:
        if action.kind == "hold":
            # Show the held English prefix calmly in the bottom live-draft strip (zero ZH flicker!).
            self._emit_interim_draft(
                session_token=session_token,
                start_ms=action.start_ms,
                end_ms=action.end_ms,
                en=action.en,
                asr_ms=action.asr_ms,
                device=action.device,
            )
            return

        if action.kind == "merge_existing" and action.target_seg_id is not None:
            seg_id = self._record_final_and_queue_translation(
                session_token=session_token,
                start_ms=action.start_ms,
                end_ms=action.end_ms,
                en=action.en,
                asr_ms=action.asr_ms,
                device=action.device,
                merged=True,
                replace_seg_id=action.target_seg_id,
            )
            self._aggregator.record_emitted(seg_id, action.start_ms, action.end_ms, action.en)
            return

        seg_id = self._record_final_and_queue_translation(
            session_token=session_token,
            start_ms=action.start_ms,
            end_ms=action.end_ms,
            en=action.en,
            asr_ms=action.asr_ms,
            device=action.device,
            merged=action.merged,
        )
        self._aggregator.record_emitted(seg_id, action.start_ms, action.end_ms, action.en)

    def _handle_final_clause(
        self,
        *,
        session_token: int,
        start_ms: int,
        end_ms: int,
        en: str,
        asr_ms: int,
        device: str,
        forced_split: bool = False,
    ) -> None:
        with self._lock:
            allow_hold = self._subtitle_mode != "fast"
        actions = self._aggregator.push_final(
            start_ms,
            end_ms,
            en,
            asr_ms=asr_ms,
            device=device,
            forced_split=forced_split,
            allow_pending_hold=allow_hold,
        )
        for action in actions:
            self._apply_aggregated_action(session_token, action)

    def _enqueue_translation_job(self, job: _TranslationJob) -> None:
        if not job.is_final:
            if self._translate_queue.qsize() >= 2:
                return
            try:
                self._translate_queue.put_nowait(job)
            except queue.Full:
                pass
            return

        try:
            self._translate_queue.put(job, timeout=2.0)
        except queue.Full:
            try:
                self._translate_queue.get_nowait()
                self._translate_queue.put_nowait(job)
            except queue.Empty:
                pass

    def _enqueue_vad_segment(self, seg: AudioSegment) -> None:
        if not seg.is_final:
            # Latest-wins eviction: drop stale waiting interim chunks while preserving all finals!
            preserved: list[Any] = []
            while True:
                try:
                    existing = self._asr_queue.get_nowait()
                except queue.Empty:
                    break
                if isinstance(existing, AudioSegment) and not existing.is_final:
                    continue
                preserved.append(existing)
            for item in preserved:
                try:
                    self._asr_queue.put_nowait(item)
                except queue.Full:
                    break
            try:
                self._asr_queue.put_nowait(seg)
            except queue.Full:
                pass
            return

        try:
            self._asr_queue.put(seg, timeout=1.0)
        except queue.Full:
            try:
                self._asr_queue.get_nowait()
                self._asr_queue.put_nowait(seg)
            except queue.Empty:
                pass

    def _on_pcm(self, samples_16k: np.ndarray) -> None:
        with self._vad_lock:
            segments = self._vad.feed(samples_16k)
        for seg in segments:
            self._enqueue_vad_segment(seg)

    def _process_asr_segment(self, session_token: int, seg: AudioSegment) -> None:
        with self._lock:
            if session_token != self._session_token:
                return
            if seg.start_ms != self._chunk_start_ms:
                self._chunk_start_ms = seg.start_ms
                tail_text = self._aggregator.pending_text or self._last_final_en or None
                glossary_terms = [
                    src for src, _dst in parse_glossary(self.translator.config.glossary)
                ]
                self._chunk_prompt = build_whisper_prompt(tail_text, glossary_terms)
            prompt = self._chunk_prompt
            prev_final = self._aggregator.pending_text or self._last_final_en

        # Skip redundant inner Silero VAD inside Whisper when our streaming Silero VAD
        # already segmented the audio (saves 35-65 ms per chunk!).
        asr_res = self.asr.transcribe(
            seg.audio,
            initial_prompt=prompt,
            use_inner_vad=not self._vad.using_silero,
            on_stage=lambda stage, msg: self._set_status(stage=stage, message=msg),
        )
        raw_en = asr_res.text.strip()
        if not raw_en:
            if seg.is_final:
                self._chunk_start_ms = -1
            return

        if not seg.is_final:
            upd = self._agreement.update(raw_en, allow_clause_flush=True)
            if upd.flush_clause:
                clause_en = dedupe_boundary_overlap(prev_final, upd.flush_clause)
                if clause_en:
                    split_ms = seg.start_ms + int((seg.end_ms - seg.start_ms) * 0.72)
                    self._handle_final_clause(
                        session_token=session_token,
                        start_ms=seg.start_ms,
                        end_ms=max(seg.start_ms + 300, split_ms),
                        en=clause_en,
                        asr_ms=asr_res.elapsed_ms,
                        device=asr_res.device,
                    )
                    prev_final = self._aggregator.pending_text or clause_en
            if upd.changed and upd.display_text:
                draft_en = dedupe_boundary_overlap(prev_final, upd.display_text)
                pending_prefix = self._aggregator.pending_text
                if pending_prefix and draft_en:
                    draft_display = stitch_english_clauses(pending_prefix, draft_en)
                else:
                    draft_display = draft_en or pending_prefix
                if draft_display:
                    self._emit_interim_draft(
                        session_token=session_token,
                        start_ms=seg.start_ms,
                        end_ms=seg.end_ms,
                        en=draft_display,
                        asr_ms=asr_res.elapsed_ms,
                        device=asr_res.device,
                    )
            return

        self._chunk_start_ms = -1
        final_en = self._agreement.finalize(raw_en)
        final_en = dedupe_boundary_overlap(prev_final, final_en)
        if not final_en:
            return

        self._handle_final_clause(
            session_token=session_token,
            start_ms=seg.start_ms,
            end_ms=seg.end_ms,
            en=final_en,
            asr_ms=asr_res.elapsed_ms,
            device=asr_res.device,
            forced_split=seg.forced_split,
        )

    def _asr_worker_loop(self, session_token: int) -> None:
        eof_reached = False
        try:
            self._set_status(stage="loading_model", message="正在准备语音识别模型...")
            device = self.asr.ensure_loaded(
                on_stage=lambda stage, msg: self._set_status(stage=stage, message=msg)
            )
            with self._lock:
                if session_token != self._session_token or not self._running:
                    return
                mode = self._source_mode
            fallback_note = f"（{self.asr.fallback_reason}）" if self.asr.fallback_reason else ""
            label = self.asr.active_device_label or device.upper()
            listen_msg = (
                f"正在实时翻译演示视频 [{label}]{fallback_note}"
                if mode == "demo_file"
                else f"正在监听系统扬声器音频 [{label}]{fallback_note}"
            )
            self._set_status(stage="listening", message=listen_msg)

            while True:
                item = self._asr_queue.get()
                if item is None:
                    flushed = self._aggregator.flush()
                    if flushed is not None:
                        self._apply_aggregated_action(session_token, flushed)
                    break
                if isinstance(item, _FlushPendingMarker):
                    if item.session_token == session_token:
                        stale = self._aggregator.flush_if_stale(silent_seconds=item.silent_seconds)
                        if stale is not None:
                            self._apply_aggregated_action(session_token, stale)
                    continue
                if isinstance(item, _EOFMarker):
                    if item.session_token == session_token:
                        flushed = self._aggregator.flush()
                        if flushed is not None:
                            self._apply_aggregated_action(session_token, flushed)
                        eof_reached = True
                    break
                try:
                    self._process_asr_segment(session_token, item)
                except Exception as exc:
                    logger.exception("Live pipeline ASR segment processing error")
                    self._set_status(stage="error", message=f"实时识别异常：{exc}")
        except Exception as exc:
            logger.exception("Live pipeline ASR worker crashed")
            self._set_status(running=False, stage="error", message=f"语音模型加载失败：{exc}")
        finally:
            if eof_reached:
                self._translate_queue.put(_EOFMarker(session_token=session_token))

    def _enqueue_refinement_job(self, job: _RefinementJob) -> None:
        try:
            self._refine_queue.put(job, timeout=1.0)
        except queue.Full:
            try:
                self._refine_queue.get_nowait()
                self._refine_queue.put_nowait(job)
            except queue.Empty:
                pass

    def _run_single_translation_job(
        self, session_token: int, job: _TranslationJob, draft_gen: int
    ) -> None:
        if job.session_token != session_token:
            return

        cfg = self.translator.config
        use_two_pass = (
            job.is_final
            and cfg.mode in ("openai", "ollama")
            and cfg.two_pass_refine
            and self._refine_thread is not None
            and self._refine_thread.is_alive()
        )

        with self._lock:
            if job.session_token != self._session_token:
                return
            ordered_ctx = self._get_context_before_locked(job.seg_id, cfg.context_window)

        if use_two_pass and cfg.fast_draft_for_llm:
            # Track 1 (Instant): deliver <280ms Pass-1 subtitle immediately, then polish in Pass 2!
            trans_res = self.translator.translate(
                job.en,
                is_final=True,
                force_free=True,
                record_context=False,
            )
        elif use_two_pass:
            # No free fast-draft requested -> delegate directly to ordered Pass-2 worker.
            en_hash = hashlib.sha1(job.en.encode("utf-8")).hexdigest()[:12]
            self._enqueue_refinement_job(
                _RefinementJob(
                    session_token=session_token,
                    seg_id=job.seg_id,
                    en=job.en,
                    en_hash=en_hash,
                    draft_zh="",
                    asr_ms=job.asr_ms,
                    device=job.device,
                )
            )
            return
        else:
            trans_res = self.translator.translate(
                job.en,
                is_final=job.is_final,
                context=ordered_ctx,
                record_context=False,
            )

        total_latency_ms = max(0, job.asr_ms + trans_res.elapsed_ms)
        err_msg = trans_res.error or ""
        needs_pass2 = use_two_pass and trans_res.provider not in (
            "passthrough_zh",
            "passthrough_symbol",
            "filler_clean",
        )

        evt_to_publish: dict[str, Any] | None = None
        refine_job_to_enqueue: _RefinementJob | None = None

        with self._lock:
            if job.session_token != self._session_token:
                return
            self._last_latency_ms = total_latency_ms
            if not needs_pass2:
                self._last_translation_error = err_msg

            if job.is_final:
                updated_seg: LiveSegment | None = None
                for idx in range(len(self._segments) - 1, -1, -1):
                    existing = self._segments[idx]
                    if existing.id == job.seg_id:
                        if existing.edited:
                            updated_seg = existing
                            self._pass2_pending_ids.discard(existing.id)
                            break
                        if existing.en != job.en:
                            updated_seg = None
                            break
                        final_zh = trans_res.zh or existing.zh
                        still_translating = bool(needs_pass2 and not final_zh)
                        updated_seg = LiveSegment(
                            id=existing.id,
                            start_ms=existing.start_ms,
                            end_ms=existing.end_ms,
                            en=existing.en,
                            zh=final_zh,
                            is_final=True,
                            latency_ms=total_latency_ms,
                            asr_ms=job.asr_ms,
                            translate_ms=trans_res.elapsed_ms,
                            starred=existing.starred,
                            edited=existing.edited,
                            device=job.device,
                            provider=trans_res.provider,
                            translating=still_translating,
                            translation_error="" if needs_pass2 else err_msg,
                            reading_ms=compute_reading_ms(final_zh, existing.en, is_final=True),
                            is_draft_only=False,
                            merged=existing.merged,
                            refined=bool(trans_res.refined and not needs_pass2),
                            translation_style=trans_res.style or cfg.style,
                        )
                        self._segments[idx] = updated_seg
                        if final_zh:
                            self._record_ordered_context_locked(existing.id, existing.en, final_zh)
                        if (
                            self._latest_subtitle is not None
                            and self._latest_subtitle.id == updated_seg.id
                        ):
                            self._latest_subtitle = updated_seg
                        break
                if updated_seg is not None:
                    evt_to_publish = updated_seg.to_event()
                if needs_pass2 and updated_seg is not None and not updated_seg.edited:
                    en_hash = hashlib.sha1(job.en.encode("utf-8")).hexdigest()[:12]
                    self._pass2_pending_ids.add(job.seg_id)
                    refine_job_to_enqueue = _RefinementJob(
                        session_token=session_token,
                        seg_id=job.seg_id,
                        en=job.en,
                        en_hash=en_hash,
                        draft_zh=updated_seg.zh,
                        asr_ms=job.asr_ms,
                        device=job.device,
                    )
                else:
                    self._pass2_pending_ids.discard(job.seg_id)
            else:
                if draft_gen != self._draft_translate_gen:
                    return
                if (
                    self._latest_subtitle is not None
                    and self._latest_subtitle.id == job.seg_id
                    and not self._latest_subtitle.is_final
                ):
                    draft_seg = LiveSegment(
                        id=job.seg_id,
                        start_ms=job.start_ms,
                        end_ms=job.end_ms,
                        en=job.en,
                        zh=trans_res.zh or self._latest_subtitle.zh,
                        is_final=False,
                        latency_ms=total_latency_ms,
                        asr_ms=job.asr_ms,
                        translate_ms=trans_res.elapsed_ms,
                        device=job.device,
                        provider=trans_res.provider,
                        translating=False,
                        translation_error=err_msg,
                        reading_ms=0,
                        is_draft_only=False,
                        merged=False,
                        refined=False,
                        translation_style=trans_res.style or cfg.style,
                    )
                    self._latest_subtitle = draft_seg
                    evt_to_publish = draft_seg.to_event()

        # Publish SSE & enqueue Pass-2 strictly OUTSIDE self._lock (zero lock contention!).
        if evt_to_publish is not None:
            self.broadcaster.publish(evt_to_publish)
        if refine_job_to_enqueue is not None:
            self._enqueue_refinement_job(refine_job_to_enqueue)

    def _has_earlier_unready_segment_locked(self, seg_id: int) -> bool:
        """Return True if an earlier non-edited finalized cue has not yet finished Pass 1/2."""
        if any(pid < seg_id for pid in self._pass2_pending_ids):
            return True
        for seg in self._segments:
            if seg.id >= seg_id:
                continue
            if seg.is_final and not seg.edited and seg.en.strip() and seg.translating:
                return True
        return False

    def _refine_worker_loop(self, session_token: int) -> None:
        """Single ordered Pass-2 async worker using a seg_id min-heap for strict context order."""
        heap: list[tuple[int, int, _RefinementJob]] = []
        seq = 0
        eof_marker: _EOFMarker | None = None
        stop_requested = False

        def _ingest(item: _RefinementJob | _EOFMarker | None) -> None:
            nonlocal seq, eof_marker, stop_requested
            if item is None:
                stop_requested = True
            elif isinstance(item, _EOFMarker):
                eof_marker = item
            elif item.session_token == session_token:
                seq += 1
                heapq.heappush(heap, (item.seg_id, seq, item))

        def _drain_ready() -> None:
            while not stop_requested:
                try:
                    nxt = self._refine_queue.get_nowait()
                except queue.Empty:
                    break
                _ingest(nxt)

        while True:
            _drain_ready()
            if stop_requested:
                break
            if not heap:
                if eof_marker is not None:
                    if eof_marker.session_token == session_token:
                        with self._lock:
                            still_same = self._session_token == session_token and self._running
                        if still_same:
                            self._set_status(
                                running=False, stage="idle", message="演示视频实时翻译已完成"
                            )
                            self._arm_idle_timer()
                    break
                _ingest(self._refine_queue.get())
                _drain_ready()
                if stop_requested or not heap:
                    continue

            # Brief bounded wait (<= 0.6s in 20ms ticks) if an earlier cue (id < top.seg_id)
            # is still finishing Pass 1 so Pass 2 executes in strict ascending seg_id order!
            top_seg_id = heap[0][0]
            wait_deadline = time.monotonic() + 0.6
            switched_to_earlier = False
            while time.monotonic() < wait_deadline:
                with self._lock:
                    if session_token != self._session_token:
                        stop_requested = True
                        break
                    earlier_unready = self._has_earlier_unready_segment_locked(top_seg_id)
                if not earlier_unready:
                    break
                try:
                    arrived = self._refine_queue.get(timeout=0.02)
                    _ingest(arrived)
                    _drain_ready()
                except queue.Empty:
                    pass
                if stop_requested:
                    break
                if heap and heap[0][0] < top_seg_id:
                    switched_to_earlier = True
                    break

            if stop_requested:
                break
            if switched_to_earlier:
                continue

            _, _, job = heapq.heappop(heap)
            if job.session_token != session_token:
                continue

            cfg = self.translator.config
            should_run = False
            ctx: list[tuple[str, str]] = []
            with self._lock:
                if job.session_token == self._session_token:
                    target: LiveSegment | None = None
                    for seg in reversed(self._segments):
                        if seg.id == job.seg_id:
                            target = seg
                            break
                    if (
                        target is not None
                        and not target.edited
                        and target.en == job.en
                        and hashlib.sha1(target.en.encode("utf-8")).hexdigest()[:12] == job.en_hash
                    ):
                        ctx = self._get_context_before_locked(job.seg_id, cfg.context_window)
                        should_run = True
                    else:
                        self._pass2_pending_ids.discard(job.seg_id)

            if not should_run:
                continue

            # Perform network/LLM polish strictly outside self._lock!
            res = self.translator.refine_with_context(
                job.en,
                job.draft_zh,
                context=ctx,
            )

            evt_to_publish: dict[str, Any] | None = None
            with self._lock:
                self._pass2_pending_ids.discard(job.seg_id)
                if job.session_token != self._session_token:
                    continue
                self._last_translation_error = res.error or ""
                for idx in range(len(self._segments) - 1, -1, -1):
                    existing = self._segments[idx]
                    if existing.id == job.seg_id:
                        if existing.edited or existing.en != job.en:
                            break
                        if (
                            hashlib.sha1(existing.en.encode("utf-8")).hexdigest()[:12]
                            != job.en_hash
                        ):
                            break
                        final_zh = res.zh or existing.zh
                        total_ms = max(0, job.asr_ms + res.elapsed_ms)
                        updated_seg = LiveSegment(
                            id=existing.id,
                            start_ms=existing.start_ms,
                            end_ms=existing.end_ms,
                            en=existing.en,
                            zh=final_zh,
                            is_final=True,
                            latency_ms=total_ms,
                            asr_ms=job.asr_ms,
                            translate_ms=res.elapsed_ms,
                            starred=existing.starred,
                            edited=existing.edited,
                            device=job.device,
                            provider=res.provider or existing.provider,
                            translating=False,
                            translation_error=res.error or "",
                            reading_ms=compute_reading_ms(final_zh, existing.en, is_final=True),
                            is_draft_only=False,
                            merged=existing.merged,
                            refined=res.refined,
                            translation_style=res.style or cfg.style,
                        )
                        self._segments[idx] = updated_seg
                        if final_zh:
                            self._record_ordered_context_locked(existing.id, existing.en, final_zh)
                        if (
                            self._latest_subtitle is not None
                            and self._latest_subtitle.id == updated_seg.id
                        ):
                            self._latest_subtitle = updated_seg
                        evt_to_publish = updated_seg.to_event(event_type="subtitle_update")
                        break
            if evt_to_publish is not None:
                self.broadcaster.publish(evt_to_publish)

    def retranslate_segments(
        self,
        *,
        segment_ids: list[int] | None = None,
        only_unrefined: bool = False,
    ) -> dict[str, Any]:
        """Batch sliding-window context polish for finalized non-edited segments in strict id order."""
        cfg = self.translator.config
        if cfg.mode == "passthrough":
            return {
                "ok": False,
                "updated": 0,
                "skipped_edited": 0,
                "total": 0,
                "provider": "passthrough",
                "error": "当前为「仅英文字幕」模式，请先选择翻译引擎后再润色。",
            }

        target_set = {int(sid) for sid in segment_ids} if segment_ids is not None else None
        with self._lock:
            snapshot = [seg for seg in self._segments if seg.is_final]
        snapshot.sort(key=lambda s: s.id)

        selected = (
            [s for s in snapshot if s.id in target_set] if target_set is not None else snapshot
        )
        total = len(selected)
        updated_count = 0
        skipped_edited = 0
        last_provider = cfg.mode
        last_error = ""

        # Build sliding window over ALL finalized segments in ascending order for maximum context!
        ctx_by_id: dict[int, tuple[str, str]] = {
            s.id: (s.en, s.zh) for s in snapshot if s.en and s.zh
        }
        all_ids = [s.id for s in snapshot]
        idx_map = {sid: i for i, sid in enumerate(all_ids)}
        win_size = max(0, min(8, int(cfg.context_window)))

        for seg in selected:
            if seg.edited:
                skipped_edited += 1
                continue
            if only_unrefined and seg.refined:
                continue
            if not seg.en.strip():
                continue

            prior_keys = [k for k in all_ids if k < seg.id and k in ctx_by_id]
            window_ctx = [ctx_by_id[k] for k in prior_keys[-win_size:]] if win_size > 0 else []
            pos = idx_map.get(seg.id, -1)
            next_en = snapshot[pos + 1].en if 0 <= pos < len(snapshot) - 1 else ""

            res = self.translator.refine_with_context(
                seg.en,
                seg.zh,
                context=window_ctx,
                next_en=next_en,
            )
            if res.provider:
                last_provider = res.provider
            if res.error:
                last_error = res.error
            failed_without_progress = bool(res.error) and not (
                res.fallback_used and not seg.zh and res.zh
            )
            if not res.zh or failed_without_progress:
                continue

            evt_to_publish: dict[str, Any] | None = None
            with self._lock:
                for i, cur in enumerate(self._segments):
                    if cur.id == seg.id:
                        if cur.edited:
                            skipped_edited += 1
                            break
                        if cur.en != seg.en:
                            break
                        polished = LiveSegment(
                            id=cur.id,
                            start_ms=cur.start_ms,
                            end_ms=cur.end_ms,
                            en=cur.en,
                            zh=res.zh,
                            is_final=True,
                            latency_ms=max(0, cur.asr_ms + res.elapsed_ms),
                            asr_ms=cur.asr_ms,
                            translate_ms=res.elapsed_ms,
                            starred=cur.starred,
                            edited=cur.edited,
                            device=cur.device,
                            provider=res.provider or cur.provider,
                            translating=False,
                            translation_error=res.error or "",
                            reading_ms=compute_reading_ms(res.zh, cur.en, is_final=True),
                            is_draft_only=False,
                            merged=cur.merged,
                            refined=res.refined,
                            translation_style=res.style or cfg.style,
                        )
                        self._segments[i] = polished
                        self._record_ordered_context_locked(cur.id, cur.en, res.zh)
                        if (
                            self._latest_subtitle is not None
                            and self._latest_subtitle.id == polished.id
                        ):
                            self._latest_subtitle = polished
                        evt_to_publish = polished.to_event(event_type="subtitle_update")
                        ctx_by_id[cur.id] = (cur.en, res.zh)
                        updated_count += 1
                        break
            if evt_to_publish is not None:
                self.broadcaster.publish(evt_to_publish)

        return {
            "ok": not (total > 0 and updated_count == 0 and skipped_edited < total and last_error),
            "updated": updated_count,
            "skipped_edited": skipped_edited,
            "total": total,
            "provider": last_provider,
            "error": last_error,
        }

    def _translate_worker_loop(self, session_token: int) -> None:
        self._draft_translate_gen = getattr(self, "_draft_translate_gen", 0)
        in_flight: set[concurrent.futures.Future[None]] = set()
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="live-tr-pool"
        ) as pool:
            while True:
                item = self._translate_queue.get()
                in_flight = {f for f in in_flight if not f.done()}
                if item is None:
                    break
                if isinstance(item, _EOFMarker):
                    if in_flight:
                        concurrent.futures.wait(in_flight, timeout=15.0)
                    if self._refine_thread is not None and self._refine_thread.is_alive():
                        self._refine_queue.put(_EOFMarker(session_token=item.session_token))
                    elif item.session_token == session_token:
                        with self._lock:
                            still_same = self._session_token == session_token and self._running
                        if still_same:
                            self._set_status(
                                running=False, stage="idle", message="演示视频实时翻译已完成"
                            )
                            self._arm_idle_timer()
                    break

                job = item
                if job.session_token != session_token:
                    continue

                if not job.is_final:
                    skipped_stale = False
                    while not self._translate_queue.empty():
                        try:
                            nxt = self._translate_queue.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is None or isinstance(nxt, _EOFMarker):
                            self._translate_queue.put(nxt)
                            break
                        if nxt.is_final:
                            job = nxt
                            break
                        job = nxt
                        skipped_stale = True
                    if skipped_stale and job.session_token != session_token:
                        continue

                with self._lock:
                    if not job.is_final:
                        self._draft_translate_gen += 1
                    gen = self._draft_translate_gen

                if len(in_flight) >= 2:
                    done_set, in_flight = concurrent.futures.wait(
                        in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    del done_set

                fut = pool.submit(self._run_single_translation_job, session_token, job, gen)
                in_flight.add(fut)

    def start(
        self,
        *,
        device_id: str | None = None,
        source_mode: str = "loopback",
        media_path: str | None = None,
        playback_rate: float | None = None,
        pacing: str | None = None,
        max_duration_s: float | None = None,
        mock_interval_ms: int = 250,
    ) -> dict[str, Any]:
        """Start live EN->ZH subtitle streaming."""
        mode = (source_mode or "loopback").strip().lower()
        if mode not in {"loopback", "demo_file", "mock"}:
            raise ValueError(f"不支持的音频来源模式：{source_mode}")

        with self._lock:
            self._cancel_idle_timer_locked()

        if self._running:
            self.stop()

        settings = self.settings_store.get()
        self.apply_settings(settings)
        with self._vad_lock:
            self._vad.reset()
        self._agreement.reset()
        self._aggregator.reset()
        self._chunk_start_ms = -1
        self._chunk_prompt = None
        self._drain_queues()

        resolved_media: Path | None = None
        if mode == "demo_file":
            if media_path and media_path.strip():
                resolved_media = Path(media_path.strip())
            else:
                resolved_media = find_demo_media()
            if resolved_media is None or not resolved_media.is_file():
                raise FileNotFoundError(
                    "未找到演示视频文件，请选择本地英文视频或确认 3b1b_llm_briefly.mp4 存在。"
                )

        with self._lock:
            self._cancel_idle_timer_locked()
            self._session_token += 1
            token = self._session_token
            self._pass2_pending_ids.clear()
            self._running = True
            self._source_mode = mode
            self._active_device_id = device_id
            self._media_path = resolved_media
            self._last_translation_error = ""
            self._last_draft_translate_ts = 0.0
            self._last_silence_flush_ts = 0.0
            self._stage = "listening" if mode == "mock" else "loading_model"
            self._message = "正在运行离线模拟字幕流..." if mode == "mock" else "正在启动实时翻译..."

        if mode == "mock":
            self._set_status(running=True, stage="listening", message="正在运行离线模拟字幕流...")
            mock_src = _MockStreamSource(
                on_segment=self._emit_segment_direct,
                on_meter=self._on_meter_frame,
                on_done=lambda: self._handle_mock_eof(token),
                interval_ms=mock_interval_ms,
                subtitle_mode=settings.subtitle_mode,
            )
            self._source = mock_src
            mock_src.start()
            return {
                "ok": True,
                "running": True,
                "source_mode": mode,
                "device_id": None,
                "media_path": None,
                "stage": "listening",
                "message": "正在运行离线模拟字幕流...",
            }

        refine_worker = threading.Thread(
            target=self._refine_worker_loop,
            args=(token,),
            name="live-refine-worker",
            daemon=True,
        )
        trans_worker = threading.Thread(
            target=self._translate_worker_loop,
            args=(token,),
            name="live-translate-worker",
            daemon=True,
        )
        asr_worker = threading.Thread(
            target=self._asr_worker_loop,
            args=(token,),
            name="live-asr-worker",
            daemon=True,
        )
        self._refine_thread = refine_worker
        self._translate_thread = trans_worker
        self._asr_thread = asr_worker
        refine_worker.start()
        trans_worker.start()
        asr_worker.start()

        try:
            if mode == "demo_file":
                assert resolved_media is not None
                src = MediaFileAudioSource(
                    resolved_media,
                    on_pcm=self._on_pcm,
                    on_eof=lambda: self._handle_media_eof(token),
                    on_error=lambda msg: self._handle_source_error(token, msg),
                    playback_rate=playback_rate,
                    pacing=pacing,
                    max_duration_s=max_duration_s,
                )
                self._source = src
                src.start()
                resolved_dev_id = None
            else:
                cap = WasapiLoopbackCapture(
                    device_id=device_id,
                    on_pcm=self._on_pcm,
                    on_error=lambda msg: self._handle_source_error(token, msg),
                )
                self._source = cap
                dev = cap.start()
                resolved_dev_id = dev.id
                with self._lock:
                    self._active_device_id = resolved_dev_id
        except Exception as exc:
            self._shutdown_workers(flush_vad=False)
            self._set_status(running=False, stage="error", message=f"无法启动音频捕获：{exc}")
            raise

        with self._lock:
            stage = self._stage
            message = self._message
        return {
            "ok": True,
            "running": True,
            "source_mode": mode,
            "device_id": resolved_dev_id,
            "media_path": str(resolved_media) if resolved_media is not None else None,
            "stage": stage,
            "message": message,
        }

    def _handle_mock_eof(self, token: int) -> None:
        with self._lock:
            if token != self._session_token or not self._running:
                return
        self._set_status(running=False, stage="idle", message="演示字幕流播放完成")
        self._arm_idle_timer()

    def _handle_media_eof(self, token: int) -> None:
        """Non-blocking EOF signal from MediaFileAudioSource thread (never deadlocks)."""
        with self._lock:
            if token != self._session_token or not self._running:
                return
        with self._vad_lock:
            final_seg = self._vad.flush()
        if final_seg is not None:
            self._enqueue_vad_segment(final_seg)
        try:
            self._asr_queue.put(_EOFMarker(session_token=token), timeout=2.0)
        except queue.Full:
            try:
                self._asr_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._asr_queue.put_nowait(_EOFMarker(session_token=token))
            except queue.Full:
                pass

    def _handle_source_error(self, token: int, message: str) -> None:
        with self._lock:
            if token != self._session_token:
                return
        self._set_status(running=False, stage="error", message=message)
        self._arm_idle_timer()

    def _drain_queues(self) -> None:
        for q in (self._asr_queue, self._translate_queue, self._refine_queue):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def _shutdown_workers(self, *, flush_vad: bool) -> None:
        with self._worker_lock:
            if flush_vad:
                with self._vad_lock:
                    final_seg = self._vad.flush()
                if final_seg is not None:
                    self._enqueue_vad_segment(final_seg)

            asr_worker = self._asr_thread
            if asr_worker is not None and asr_worker.is_alive():
                try:
                    self._asr_queue.put(None, timeout=1.0)
                except queue.Full:
                    while True:
                        try:
                            self._asr_queue.get_nowait()
                        except queue.Empty:
                            break
                    try:
                        self._asr_queue.put_nowait(None)
                    except queue.Full:
                        pass
                if threading.current_thread() is not asr_worker:
                    asr_worker.join(timeout=8.0)
            self._asr_thread = None

            trans_worker = self._translate_thread
            if trans_worker is not None and trans_worker.is_alive():
                try:
                    self._translate_queue.put(None, timeout=1.0)
                except queue.Full:
                    try:
                        self._translate_queue.get_nowait()
                        self._translate_queue.put_nowait(None)
                    except queue.Empty:
                        pass
                if threading.current_thread() is not trans_worker:
                    trans_worker.join(timeout=8.0)
            self._translate_thread = None

            refine_worker = self._refine_thread
            if refine_worker is not None and refine_worker.is_alive():
                try:
                    self._refine_queue.put(None, timeout=1.0)
                except queue.Full:
                    try:
                        self._refine_queue.get_nowait()
                        self._refine_queue.put_nowait(None)
                    except queue.Empty:
                        pass
                if threading.current_thread() is not refine_worker:
                    refine_worker.join(timeout=8.0)
            self._refine_thread = None

    def stop(self) -> dict[str, Any]:
        """Stop capture cleanly, drain pending utterances & translations, and arm idle unload."""
        source = self._source
        self._source = None
        if source is not None:
            try:
                source.stop()
            except Exception as exc:
                logger.debug("Error stopping audio source: %s", exc)

        was_mock = self._source_mode == "mock"
        self._shutdown_workers(flush_vad=not was_mock)
        self._set_status(running=False, stage="idle", message="已停止实时翻译")
        self._arm_idle_timer()
        with self._lock:
            count = len(self._segments)
        return {"ok": True, "running": False, "segments_count": count}

    def close(self) -> None:
        with self._lock:
            self._cancel_idle_timer_locked()
        self.stop()
        with self._lock:
            self._cancel_idle_timer_locked()
        self.translator.close()


__all__ = [
    "DANGLING_TAIL_WORDS",
    "HARD_DANGLING_TAIL_WORDS",
    "MOCK_DEMO_SEGMENTS",
    "VALID_READING_PACES",
    "VALID_SUBTITLE_MODES",
    "AggregatedAction",
    "AgreementUpdate",
    "AppSettings",
    "LivePipelineController",
    "LiveSegment",
    "LocalAgreementTracker",
    "SSEBroadcaster",
    "SentenceAggregator",
    "SettingsStore",
    "compute_reading_ms",
    "dedupe_boundary_overlap",
    "has_terminal_sentence_punct",
    "is_dangling_clause",
    "is_hard_dangling_clause",
    "mask_api_key",
    "split_into_sentence_units",
    "stitch_english_clauses",
]
