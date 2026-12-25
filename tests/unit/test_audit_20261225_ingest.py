from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pysubs2
import pytest

from clip_atlas.errors import InputError
from clip_atlas.ingest import ingest_bundle, parse_subtitle_file
from clip_atlas.ingest.tracks import _is_duplicate_track, merge_parsed_tracks
from clip_atlas.schema import MAX_SUBTITLE_BYTES, Cue, MediaBundle, SourceKind
from clip_atlas.sources import load_local_source


def test_local_subtitle_discovery_case_insensitive_and_collects_variants(tmp_path: Path) -> None:
    vid = tmp_path / "Lecture.mp4"
    vid.write_bytes(b"fake-video")
    (tmp_path / "lecture.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", "utf-8")
    bundle_case = load_local_source(vid)
    assert [Path(p).name for p in bundle_case.subtitle_paths] == ["lecture.en.srt"]

    (tmp_path / "Lecture.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", "utf-8")
    bundle_both = load_local_source(vid)
    names = [Path(p).name for p in bundle_both.subtitle_paths]
    assert names == ["Lecture.srt", "lecture.en.srt"]


def test_subtitles_br_literal_newline_entities_utf16_cap_and_ass_sniff(tmp_path: Path) -> None:
    srt = tmp_path / "code_and_br.srt"
    srt.write_text(
        "1\n00:00:00,500 --> 00:00:02,000\nhello<br>world\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\n你好\\nHello world\n\n"
        "3\n00:00:06,000 --> 00:00:08,000\n"
        "<b>bold</b> &lt;b&gt;literal&lt;/b&gt; vector&lt;int&gt;\n",
        encoding="utf-8",
    )
    cues, is_bi = parse_subtitle_file(srt)
    assert is_bi is False
    assert [c.text_primary for c in cues] == [
        "hello world",
        "你好\\nHello world",
        "bold <b>literal</b> vector<int>",
    ]
    assert all(c.text_secondary is None for c in cues)

    ass_soft = tmp_path / "soft.ass"
    ass_soft.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,你好世界\\nHello world\n",
        encoding="utf-8",
    )
    ass_cues, ass_bi = parse_subtitle_file(ass_soft)
    assert ass_bi is True
    assert (ass_cues[0].text_primary, ass_cues[0].text_secondary) == ("你好世界", "Hello world")

    ass_as_srt = tmp_path / "no_styles_ass.srt"
    ass_as_srt.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello ASS\n",
        encoding="utf-8",
    )
    sniffed_ass, _ = parse_subtitle_file(ass_as_srt)
    assert [c.text_primary for c in sniffed_ass] == ["Hello ASS"]

    vtt_ambig = tmp_path / "ambig.unknown"
    vtt_ambig.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nSniffed VTT\n", "utf-8")
    with patch(
        "clip_atlas.ingest.subtitles.pysubs2.formats.autodetect_format",
        side_effect=pysubs2.exceptions.FormatAutodetectionError("forced", []),
    ):
        vtt_cues, _ = parse_subtitle_file(vtt_ambig)
    assert [c.text_primary for c in vtt_cues] == ["Sniffed VTT"]

    utf16_no_bom = tmp_path / "utf16_nobom.srt"
    utf16_no_bom.write_bytes(
        "1\n00:00:00,500 --> 00:00:02,000\nNoBOM UTF16LE Subtitle Test\n".encode("utf-16-le")
    )
    u16_cues, _ = parse_subtitle_file(utf16_no_bom)
    assert [c.text_primary for c in u16_cues] == ["NoBOM UTF16LE Subtitle Test"]

    huge = tmp_path / "huge.srt"
    with huge.open("wb") as fh:
        fh.truncate(MAX_SUBTITLE_BYTES + 1)
    with pytest.raises(InputError, match="byte cap"):
        parse_subtitle_file(huge)


def test_duplicate_track_dedup_unequal_len_and_bilingual_mirrors() -> None:
    assert _is_duplicate_track([], [Cue(id=0, start_ms=0, end_ms=1000, text_primary="A")]) is False
    assert merge_parsed_tracks([([], False)]) == ([], False)

    # 1. Unequal-length mirror (3 vs 2) deduplicates & keeps richer 3-cue track
    t_short = [
        Cue(id=0, start_ms=0, end_ms=1000, text_primary="Same A"),
        Cue(id=1, start_ms=5000, end_ms=6000, text_primary="Same B"),
    ]
    t_long = [
        *t_short,
        Cue(id=2, start_ms=10_000, end_ms=11_000, text_primary="Same C"),
    ]
    merged_up, bi_up = merge_parsed_tracks([(t_short, False), (t_long, False)])
    merged_keep, bi_keep = merge_parsed_tracks([(t_long, False), (t_short, False)])
    assert bi_up is False
    assert bi_keep is False
    assert [c.text_primary for c in merged_up] == ["Same A", "Same B", "Same C"]
    assert [c.text_primary for c in merged_keep] == ["Same A", "Same B", "Same C"]

    # 2. Duplicate bilingual tracks (talk.srt + talk.vtt) deduplicate to 1 bilingual track
    bi_cue = Cue(
        id=0, start_ms=0, end_ms=2000, text_primary="你好世界", text_secondary="Hello world"
    )
    bi_merged, is_bi = merge_parsed_tracks([([bi_cue], True), ([bi_cue], True)])
    assert is_bi is True
    assert len(bi_merged) == 1

    # 3. Monolingual subset mirror + bilingual track upgrades to bilingual track
    mono_subset = [Cue(id=0, start_ms=0, end_ms=2000, text_primary="Hello world")]
    sub_merged, sub_bi = merge_parsed_tracks([(mono_subset, False), ([bi_cue], True)])
    assert sub_bi is True
    assert len(sub_merged) == 1
    assert sub_merged[0].text_primary == "你好世界"


def test_multi_track_pairing_identical_cue_suppression_and_empty_secondary(
    tmp_path: Path,
) -> None:
    # 1. Per-cue identical text in paired bilingual tracks suppresses duplicate secondary
    p_mix = [
        Cue(id=0, start_ms=0, end_ms=1000, text_primary="OK"),
        Cue(id=1, start_ms=3000, end_ms=4000, text_primary="第一句"),
        Cue(id=2, start_ms=6000, end_ms=7000, text_primary="第二句"),
    ]
    s_mix = [
        Cue(id=0, start_ms=50, end_ms=1000, text_primary="ok"),
        Cue(id=1, start_ms=3050, end_ms=4000, text_primary="First line"),
        Cue(id=2, start_ms=6050, end_ms=7000, text_primary="Second line"),
    ]
    paired_mix, mix_bi = merge_parsed_tracks([(p_mix, False), (s_mix, False)])
    assert mix_bi is True
    assert paired_mix[0].text_secondary is None
    assert paired_mix[1].text_secondary == "First line"

    # 2. Three tracks: 2 aligned + 1 overlapping extra -> extra skipped; + 1 disjoint -> kept
    extra_overlap = [Cue(id=0, start_ms=100, end_ms=900, text_primary="Troisième langue")]
    extra_disjoint = [Cue(id=0, start_ms=60_000, end_ms=62_000, text_primary="Bonus epilogue")]
    three_ov, ov_bi = merge_parsed_tracks([(p_mix, False), (s_mix, False), (extra_overlap, False)])
    assert ov_bi is True
    assert len(three_ov) == 3

    three_disj, disj_bi = merge_parsed_tracks(
        [(extra_disjoint, False), (p_mix, False), (s_mix, False)]
    )
    assert disj_bi is True
    assert len(three_disj) == 4
    assert any(c.text_primary == "Bonus epilogue" for c in three_disj)

    # 3. Three disjoint tracks -> concatenated, non-bilingual
    d1 = [Cue(id=0, start_ms=0, end_ms=1000, text_primary="Part one")]
    d2 = [Cue(id=0, start_ms=20_000, end_ms=21_000, text_primary="Part two")]
    d3 = [Cue(id=0, start_ms=40_000, end_ms=41_000, text_primary="Part three")]
    disj_all, disj_all_bi = merge_parsed_tracks([(d1, False), (d2, False), (d3, False)])
    assert disj_all_bi is False
    assert len(disj_all) == 3

    # 4. Empty secondary file skipped with warning; all empty or bad secondary raises InputError
    good = tmp_path / "good.srt"
    good.write_text("1\n00:00:00,000 --> 00:00:02,000\nValid track\n", "utf-8")
    empty1 = tmp_path / "empty1.srt"
    empty1.write_text("   ", "utf-8")
    empty2 = tmp_path / "empty2.srt"
    empty2.write_text("", "utf-8")
    parsed_skip = ingest_bundle(
        MediaBundle(
            source_kind=SourceKind.LOCAL_AUDIO,
            title="SkipEmpty",
            subtitle_paths=[str(good), str(empty1)],
        )
    )
    assert [c.text_primary for c in parsed_skip.cues] == ["Valid track"]

    with pytest.raises(InputError, match="empty"):
        ingest_bundle(
            MediaBundle(
                source_kind=SourceKind.LOCAL_AUDIO,
                title="AllEmpty",
                subtitle_paths=[str(empty1), str(empty2)],
            )
        )
    with pytest.raises(InputError, match="not found"):
        ingest_bundle(
            MediaBundle(
                source_kind=SourceKind.LOCAL_AUDIO,
                title="MissingSecond",
                subtitle_paths=[str(good), str(tmp_path / "ghost.srt")],
            )
        )
