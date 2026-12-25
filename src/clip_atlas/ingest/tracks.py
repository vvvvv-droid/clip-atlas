from __future__ import annotations

from clip_atlas.schema import Cue

DUAL_TRACK_COUNT = 2
BILINGUAL_SYNC_TOLERANCE_MS = 600
MIN_DUAL_SYNC_RATIO = 0.5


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


def merge_parsed_tracks(tracks: list[tuple[list[Cue], bool]]) -> tuple[list[Cue], bool]:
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
    return all_cues, any_bilingual
