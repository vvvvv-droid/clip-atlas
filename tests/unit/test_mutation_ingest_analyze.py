from __future__ import annotations

import io
import json
import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from clip_atlas.analyze import budget, frame_ops, keyframes, segmenter
from clip_atlas.ingest import media, subtitles, tracks
from clip_atlas.schema import (
    MAX_DURATION_MS,
    Chapter,
    Cue,
    MediaBundle,
    ParsedMedia,
    RawChapter,
    SourceKind,
)


def _make_png(seed: int, size: tuple[int, int] = (240, 135)) -> bytes:
    img = Image.new("RGB", size)
    px = img.load()
    assert px is not None
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = (
                (x * (seed + 3) + y * 5) % 256,
                (y * (seed + 7) + x * 2) % 256,
                ((x ^ y) * (seed + 11)) % 256,
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_subtitles_merge_reindexing_and_media_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srt = tmp_path / "short.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:00,500\nHi\n\n"
        "2\n00:00:00,600 --> 00:00:01,000\nthere friend\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\nStandalone full sentence.\n",
        encoding="utf-8",
    )
    cues, is_bi = subtitles.parse_subtitle_file(srt)
    assert is_bi is False
    assert [c.id for c in cues] == [0, 1]
    assert cues[0].text_primary == "Hi there friend"

    # media._parse_fps & _parse_duration_ms boundaries
    assert media._parse_fps("30/0") is None
    assert media._parse_duration_ms("0.5") == 500
    assert media._parse_duration_ms(MAX_DURATION_MS // 1000) == MAX_DURATION_MS

    # media.probe_media passes exact timeout=30 & check=False
    fake_json = json.dumps({"format": {"duration": "2.5"}, "streams": [], "chapters": []})

    def fake_ffprobe(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 30
        assert kwargs["check"] is False
        return subprocess.CompletedProcess(cmd, 0, stdout=fake_json, stderr="")

    with (
        patch("clip_atlas.ingest.media._resolve_binary", return_value="/bin/ffprobe"),
        patch("clip_atlas.ingest.media.subprocess.run", side_effect=fake_ffprobe),
    ):
        probed = media.probe_media(tmp_path / "dummy.mp4")
    assert probed.duration_ms == 2500

    # Bug #4 fix: zero container duration preserves pre-populated bundle.duration_ms
    dummy_mp4 = tmp_path / "v.mp4"
    dummy_mp4.write_bytes(b"mp4")
    monkeypatch.setattr(
        media,
        "probe_media",
        lambda *_a, **_k: media.MediaProbeResult(duration_ms=0, fps=None, has_video=True),
    )
    bundle = MediaBundle(
        source_kind=SourceKind.LOCAL_VIDEO,
        title="WebDL",
        duration_ms=12_345,
        media_path=str(dummy_mp4),
    )
    parsed = media.ingest_bundle(bundle)
    assert parsed.bundle.duration_ms == 12_345


def test_tracks_empty_guard_equidistant_tiebreak_and_overlap_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    c0 = Cue(id=0, start_ms=1000, end_ms=2000, text_primary="hello")
    assert tracks._try_pair_dual_tracks([c0], []) is None
    assert tracks._try_pair_dual_tracks([], [c0]) is None

    # Equidistant secondary cues (delta=200 for both 800 and 1200) deterministically pick earlier
    sec_early = Cue(id=0, start_ms=800, end_ms=1100, text_primary="early")
    sec_late = Cue(id=1, start_ms=1200, end_ms=1500, text_primary="late")
    paired = tracks._try_pair_dual_tracks([c0], [sec_early, sec_late])
    assert paired is not None
    assert paired[0].text_secondary == "early"

    # 3 overlapping unique tracks triggers warning via DUAL_TRACK_COUNT=2
    t1 = ([Cue(id=0, start_ms=0, end_ms=1000, text_primary="alpha")], False)
    t2 = ([Cue(id=0, start_ms=0, end_ms=1000, text_primary="beta")], False)
    t3 = ([Cue(id=0, start_ms=100, end_ms=1100, text_primary="gamma")], False)
    with caplog.at_level(logging.WARNING, logger="clip_atlas.ingest.tracks"):
        merged_cues, is_bi = tracks.merge_parsed_tracks([t1, t2, t3])
    assert is_bi is True
    assert len(merged_cues) == 1
    assert "Skipping extra overlapping subtitle track(s)" in caplog.text


def test_segmenter_texttiling_scene_snap_pauses_and_overlapping_embedded() -> None:
    # 1. Homogeneous cues yield zero TextTiling valleys (kills inverted valley condition)
    same = [
        Cue(id=i, start_ms=i * 1000, end_ms=i * 1000 + 900, text_primary="quantum physics waves")
        for i in range(8)
    ]
    assert segmenter._precompute_texttiling_valleys(same) == set()

    # 2. 9 cues (6 topic A + 3 topic B) isolate valley at 6, not 3 (kills sliding-window -1->-2)
    shifted = [
        Cue(
            id=i,
            start_ms=i * 1000,
            end_ms=i * 1000 + 900,
            text_primary="python compiler bytecode" if i < 6 else "italian pasta recipe",
        )
        for i in range(9)
    ]
    valleys = segmenter._precompute_texttiling_valleys(shifted)
    assert 6 in valleys
    assert 3 not in valleys

    # 3. Single-token window (norm_sq == 1) adjacent to empty punctuation window triggers valley
    tiny = [
        Cue(id=0, start_ms=0, end_ms=500, text_primary="alpha"),
        Cue(id=1, start_ms=500, end_ms=1000, text_primary="..."),
        Cue(id=2, start_ms=1000, end_ms=1500, text_primary="..."),
        Cue(id=3, start_ms=1500, end_ms=2000, text_primary="..."),
        Cue(id=4, start_ms=2000, end_ms=2500, text_primary="..."),
        Cue(id=5, start_ms=2500, end_ms=3000, text_primary="..."),
    ]
    assert 3 in segmenter._precompute_texttiling_valleys(tiny)

    # 4. Forward scene snap & exact 2000ms backward boundary
    assert segmenter._is_near_scene(4000, [5500]) is True
    assert segmenter._is_near_scene(7000, [5000]) is True
    assert segmenter._is_near_scene(7001, [5000]) is False

    # 5. Consecutive pauses respect MIN_CHAPTER_CUES on 2nd split & pause checks idx-1 (not idx-2)
    consec = [
        Cue(id=0, start_ms=0, end_ms=1000, text_primary="alpha beta"),
        Cue(id=1, start_ms=1100, end_ms=2000, text_primary="alpha beta"),
        Cue(id=2, start_ms=6000, end_ms=7000, text_primary="alpha beta"),
        Cue(id=3, start_ms=12000, end_ms=13000, text_primary="alpha beta"),
        Cue(id=4, start_ms=13100, end_ms=14000, text_primary="alpha beta"),
    ]
    assert segmenter._find_split_indices(consec, []) == [0, 2]

    long_cue = [
        Cue(id=0, start_ms=0, end_ms=1000, text_primary="alpha beta"),
        Cue(id=1, start_ms=1000, end_ms=5000, text_primary="alpha beta"),
        Cue(id=2, start_ms=5100, end_ms=6000, text_primary="alpha beta"),
    ]
    assert segmenter._find_split_indices(long_cue, []) == [0]

    # 6. Overlapping embedded chapters fall back to enclosing earlier chapter
    bundle = MediaBundle(
        source_kind=SourceKind.LOCAL_AUDIO,
        title="Overlap",
        duration_ms=15_000,
        embedded_chapters=[
            RawChapter(title="Outer", start_ms=0, end_ms=15_000),
            RawChapter(title="Inner", start_ms=5000, end_ms=8000),
        ],
    )
    parsed = ParsedMedia(
        bundle=bundle,
        cues=[Cue(id=0, start_ms=10_000, end_ms=11_000, text_primary="Back in outer")],
    )
    chs, out_cues = segmenter.segment_chapters(parsed)
    assert out_cues[0].chapter_id == 0
    assert chs[0].cue_ids == [0]


def test_keyframes_version_boundary_coverage_and_subprocess_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Exact FFmpeg 5.1 vs 5.0 boundary
    def fake_ver(ver_str: str) -> list[str]:
        done = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=ver_str, stderr="")
        with (
            patch("clip_atlas.analyze.keyframes.resolve_ffmpeg", return_value="/bin/ffmpeg"),
            patch("clip_atlas.analyze.keyframes.subprocess.run", return_value=done),
        ):
            return keyframes.detect_ffmpeg_fps_mode()

    assert fake_ver("ffmpeg version 5.1.0 Copyright") == ["-fps_mode", "vfr"]
    assert fake_ver("ffmpeg version 5.0.2 Copyright") == ["-vsync", "vfr"]

    # 2. extract_scene_frames propagates chapters & passes check=False; _extract_single_frame too
    png = _make_png(1, size=(64, 36))
    ch0 = Chapter(id=0, title="A", start_ms=0, end_ms=5000)
    ch1 = Chapter(id=1, title="B", start_ms=5000, end_ms=10_000)

    def fake_scene_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        out_dir = Path(cmd[-1]).parent
        (out_dir / "frame_0001.png").write_bytes(png)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="", stderr="[Parsed_showinfo_1] n:0 pts_time:7.000"
        )

    def fake_single_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        Path(cmd[-1]).write_bytes(png)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch("clip_atlas.analyze.keyframes.resolve_ffmpeg", return_value="/bin/ffmpeg"),
        patch("clip_atlas.analyze.keyframes.detect_ffmpeg_fps_mode", return_value=["-fps_mode"]),
        patch("clip_atlas.analyze.keyframes.subprocess.run", side_effect=fake_scene_run),
    ):
        frames = keyframes.extract_scene_frames(tmp_path / "m.mp4", chapters=[ch0, ch1])
    assert len(frames) == 1
    assert frames[0].chapter_id == 1

    with (
        patch("clip_atlas.analyze.keyframes.resolve_ffmpeg", return_value="/bin/ffmpeg"),
        patch("clip_atlas.analyze.keyframes.subprocess.run", side_effect=fake_single_run),
    ):
        assert keyframes._extract_single_frame(tmp_path / "m.mp4", 1000, "ffmpeg") == png


def test_finalize_keyframes_coverage_and_min_needed_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png = _make_png(1, size=(64, 36))
    ch0 = Chapter(id=0, title="A", start_ms=0, end_ms=5000)
    ch1 = Chapter(id=1, title="B", start_ms=5000, end_ms=10_000)
    fb_calls: list[int] = []

    def stub_single(_p: Path, ts_ms: int, _bin: str) -> bytes | None:
        fb_calls.append(ts_ms)
        return png

    monkeypatch.setattr(keyframes, "_extract_single_frame", stub_single)
    f_ch0 = budget.RawFrame(0, 0, png, "0000000000000000", 1.0)
    f_ch1 = budget.RawFrame(6000, 1, png, "ffffffffffffffff", 1.0)

    # Full coverage -> 0 fallback calls
    fb_calls.clear()
    full = keyframes.finalize_keyframes([f_ch0, f_ch1], tmp_path / "m.mp4", [ch0, ch1], 10_000)
    assert len(full) == 2
    assert fb_calls == []

    # Partial coverage (ch1 missing) -> fallback fetches ch1 (5000ms), both covered
    fb_calls.clear()
    partial = keyframes.finalize_keyframes([f_ch0], tmp_path / "m.mp4", [ch0, ch1], 10_000)
    assert fb_calls == [5000]
    assert {f.chapter_id for f in partial} == {0, 1}

    # Empty chapters + empty scene frames -> uniform fallback triggered
    fb_calls.clear()
    empty_ch = keyframes.finalize_keyframes([], tmp_path / "m.mp4", [], 8000)
    assert len(fb_calls) == 4
    assert len(empty_ch) >= 1

    # len(combined) == min_needed (2) with 2 same-pHash frames skips extra dedupe pass
    f_ch0_b = budget.RawFrame(2500, 0, png, "000000000000000f", 1.0)
    f_ch0_dup = budget.RawFrame(4500, 0, png, "000000000000000f", 1.0)
    monkeypatch.setattr(keyframes, "_fallback_uniform_frames", lambda *_a, **_k: [f_ch0_dup])
    exact_min = keyframes.finalize_keyframes([f_ch0_b], tmp_path / "m.mp4", [ch0, ch1], 10_000)
    assert len(exact_min) == 2


def test_budget_tier4_extras_and_exact_wire_boundaries() -> None:
    imgs = [_make_png(seed) for seed in (1, 2, 3)]
    raws = [
        budget.RawFrame(1000, 0, imgs[0], "0000000000000000", score=1.0),
        budget.RawFrame(3000, 0, imgs[1], "000000000000ffff", score=0.9),
        budget.RawFrame(5000, 0, imgs[2], "ffff000000000000", score=0.2),
    ]
    w_low, q_low = budget.QUALITY_TIERS[-1]
    tier4_costs = [
        budget._item_wire_bytes(
            budget._encode_pil_webp_uri(budget._decode_rgb_base(im), w_low, q_low)
        )
        for im in imgs
    ]
    # Pick budget strictly below 3-frame tier-4 total, yet fitting anchor + best extra
    chosen_budget = tier4_costs[0] + tier4_costs[1]
    assert chosen_budget < sum(tier4_costs)
    kfs = budget.allocate_keyframe_budget(raws, chosen_budget)
    assert [k.timestamp_ms for k in kfs] == [1000, 3000]

    # _thin_anchor_pool exact wire-byte boundaries (<= vs <)
    pool = [
        (raws[0], "data:image/webp;base64," + "A" * 40),
        (raws[1], "data:image/webp;base64," + "B" * 80),
    ]
    c0 = budget._item_wire_bytes(pool[0][1])
    c1 = budget._item_wire_bytes(pool[1][1])
    assert len(budget._thin_anchor_pool(pool, c0 + c1)) == 2
    assert len(budget._thin_anchor_pool(pool, c0)) == 1


def test_frame_ops_phash_anchors_bursts_and_fallback_targets(tmp_path: Path) -> None:
    png = _make_png(5, size=(64, 36))

    # 1. Default preserve_chapter_anchors=False dedupes across chapters; base-16 high-nibble 1-bit
    f0 = budget.RawFrame(0, 0, png, "0000000000000000", 1.0)
    f1 = budget.RawFrame(5000, 1, png, "1000000000000000", 1.0)
    assert len(frame_ops._dedupe_by_phash([f0, f1])) == 1
    assert len(frame_ops._dedupe_by_phash([f0, f1], preserve_chapter_anchors=True)) == 2

    # 2. _chapter_anchor_timestamps exact boundaries (20s & 30s) and cleaned constant lead-in
    ch_20s = Chapter(id=0, title="20s", start_ms=1000, end_ms=21_000)
    ch_30s = Chapter(id=1, title="30s", start_ms=0, end_ms=30_000)
    assert frame_ops._chapter_anchor_timestamps(ch_20s) == [(5000, 0)]
    assert frame_ops._chapter_anchor_timestamps(ch_30s) == [(4000, 1), (15_000, 1)]

    # 3. _thin_temporal_bursts exact 1800ms boundary
    b0 = budget.RawFrame(1000, 0, png, "0", 1.0)
    b_drop = budget.RawFrame(2799, 0, png, "1", 1.0)
    b_keep = budget.RawFrame(2800, 0, png, "2", 1.0)
    assert [f.timestamp_ms for f in frame_ops._thin_temporal_bursts([b0, b_drop, b_keep])] == [
        1000,
        2800,
    ]

    # 4. collect_scene_frames monotonic +1000ms fallback when stderr has fewer pts_time than PNGs
    (tmp_path / "frame_0001.png").write_bytes(png)
    (tmp_path / "frame_0002.png").write_bytes(png)
    collected = frame_ops.collect_scene_frames(tmp_path, "[Parsed_showinfo_0] pts_time:5.000", [])
    assert [f.timestamp_ms for f in collected] == [5000, 6000]

    # 5. build_fallback_targets exact uniform spacing & duration_ms - 200 clamp
    assert frame_ops.build_fallback_targets([], duration_ms=20_000) == [
        (0, 0),
        (5000, 0),
        (10_000, 0),
        (15_000, 0),
    ]
    assert frame_ops.build_fallback_targets([], duration_ms=2000) == [
        (0, 0),
        (1000, 0),
        (1800, 0),
    ]
