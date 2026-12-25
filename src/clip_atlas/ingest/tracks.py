from __future__ import annotations

import logging

from clip_atlas.schema import Cue

logger = logging.getLogger(__name__)

DUAL_TRACK_COUNT = 2
BILINGUAL_SYNC_TOLERANCE_MS = 600
MIN_DUAL_SYNC_RATIO = 0.5


def _norm_text(text: str) -> str:
    return " ".join(text.split()).casefold()


def _cue_text_set(cue: Cue) -> set[str]:
    texts = {_norm_text(cue.text_primary)}
    if cue.text_secondary is not None:
        texts.add(_norm_text(cue.text_secondary))
    texts.discard("")
    return texts


def _align_sorted_tracks(primary: list[Cue], secondary: list[Cue]) -> dict[int, int]:
    """Map primary index -> best unique secondary index within sync tolerance."""
    matches: dict[int, int] = {}
    used_sec: set[int] = set()
    sec_cursor = 0
    for p_idx, p_cue in enumerate(primary):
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
            matches[p_idx] = best_idx
    return matches


def _try_pair_dual_tracks(primary: list[Cue], secondary: list[Cue]) -> list[Cue] | None:
    if not primary or not secondary:
        return None
    pri = sorted(primary, key=lambda c: (c.start_ms, c.end_ms))
    sec = sorted(secondary, key=lambda c: (c.start_ms, c.end_ms))
    matches = _align_sorted_tracks(pri, sec)
    if len(matches) / min(len(pri), len(sec)) < MIN_DUAL_SYNC_RATIO:
        return None
    paired: list[Cue] = []
    for p_idx, p_cue in enumerate(pri):
        s_idx = matches.get(p_idx)
        if s_idx is None:
            paired.append(p_cue)
            continue
        s_cue = sec[s_idx]
        sec_text = (
            None
            if _norm_text(p_cue.text_primary) == _norm_text(s_cue.text_primary)
            else s_cue.text_primary
        )
        paired.append(
            p_cue.model_copy(
                update={"end_ms": max(p_cue.end_ms, s_cue.end_ms), "text_secondary": sec_text}
            )
        )
    used_sec = set(matches.values())
    leftovers = [s for idx, s in enumerate(sec) if idx not in used_sec]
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
    if not primary or not secondary:
        return False
    pri = sorted(primary, key=lambda c: (c.start_ms, c.end_ms))
    sec = sorted(secondary, key=lambda c: (c.start_ms, c.end_ms))
    matches = _align_sorted_tracks(pri, sec)
    same = 0
    for p_idx, s_idx in matches.items():
        p_set = _cue_text_set(pri[p_idx])
        s_set = _cue_text_set(sec[s_idx])
        if p_set <= s_set or s_set <= p_set:
            same += 1
    return same / min(len(pri), len(sec)) >= MIN_DUAL_SYNC_RATIO


def _dedupe_tracks(tracks: list[tuple[list[Cue], bool]]) -> list[tuple[list[Cue], bool]]:
    unique: list[tuple[list[Cue], bool]] = []
    for cues, is_bi in tracks:
        dup_idx = next(
            (i for i, (u_cues, _) in enumerate(unique) if _is_duplicate_track(u_cues, cues)),
            None,
        )
        if dup_idx is None:
            unique.append((cues, is_bi))
            continue
        prev_cues, prev_bi = unique[dup_idx]
        if (is_bi, len(cues)) > (prev_bi, len(prev_cues)):
            unique[dup_idx] = (cues, is_bi)
    return unique


def _find_aligned_pair(
    unique: list[tuple[list[Cue], bool]],
) -> tuple[int, int, list[Cue]] | None:
    mono_idxs = [i for i, (_, is_bi) in enumerate(unique) if not is_bi]
    for pos, idx_a in enumerate(mono_idxs):
        left = _flatten_monolingual_track(unique[idx_a][0])
        for idx_b in mono_idxs[pos + 1 :]:
            right = _flatten_monolingual_track(unique[idx_b][0])
            paired = _try_pair_dual_tracks(left, right)
            if paired is not None:
                return idx_a, idx_b, paired
    return None


def _tracks_overlap_in_time(primary: list[Cue], secondary: list[Cue]) -> bool:
    pri = sorted(primary, key=lambda c: (c.start_ms, c.end_ms))
    sec = sorted(secondary, key=lambda c: (c.start_ms, c.end_ms))
    return bool(_align_sorted_tracks(pri, sec))


def merge_parsed_tracks(tracks: list[tuple[list[Cue], bool]]) -> tuple[list[Cue], bool]:
    non_empty = [(cues, is_bi) for cues, is_bi in tracks if cues]
    if not non_empty:
        return [], False
    unique = _dedupe_tracks(non_empty)
    if len(unique) == 1:
        return list(unique[0][0]), unique[0][1]
    found = _find_aligned_pair(unique)
    if found is not None:
        idx_a, idx_b, paired = found
        extras = [
            cues
            for k, (cues, _) in enumerate(unique)
            if k not in {idx_a, idx_b} and not _tracks_overlap_in_time(paired, cues)
        ]
        if len(extras) < len(unique) - DUAL_TRACK_COUNT:
            logger.warning("Skipping extra overlapping subtitle track(s) after bilingual pair.")
        return [*paired, *(cue for group in extras for cue in group)], True
    return [cue for cues, _ in unique for cue in cues], any(is_bi for _, is_bi in unique)
