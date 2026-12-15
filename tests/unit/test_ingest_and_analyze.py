from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest
from PIL import Image

from clip_atlas.analyze import (
    allocate_keyframe_budget,
    analyze_media,
    compute_dynamic_frame_budget,
    detect_ffmpeg_fps_mode,
    segment_chapters,
)
from clip_atlas.analyze.keyframes import RawFrame
from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.ingest import ingest_bundle, parse_subtitle_file, probe_media
from clip_atlas.ingest.media import _extract_chapters, _parse_fps
from clip_atlas.schema import Cue, MediaBundle, ParsedMedia, RawChapter, SourceKind
from clip_atlas.sources import load_local_source

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HERMES_FFMPEG_DIR = (
    Path.home() / "AppData" / "Local" / "hermes" / "tools" / "ffmpeg-9.0.1-win32-x64" / "bin"
)


def _find_tool(name: str) -> str:
    on_path = shutil.which(name)
    if on_path:
        return on_path
    exe = HERMES_FFMPEG_DIR / f"{name}.exe"
    if exe.is_file():
        return str(exe)
    return name


def test_dirty_gbk_srt_cleaning_and_bilingual_split() -> None:
    cues, is_bi = parse_subtitle_file(FIXTURES / "dirty_sample.srt")
    assert is_bi is True
    assert len(cues) == 3
    assert [c.id for c in cues] == [0, 1, 2]
    assert cues[0].start_ms <= cues[1].start_ms <= cues[2].start_ms
    assert "GBK" in cues[0].text_primary
    assert cues[0].text_secondary == "Hello world GBK subtitle"
    assert "{\\an8}" not in cues[1].text_primary
    assert "<b>" not in cues[1].text_primary
    assert "<img" not in cues[1].text_primary
    assert "onerror" not in cues[1].text_primary


def test_dirty_youtube_vtt_rolling_dedup() -> None:
    cues, _ = parse_subtitle_file(FIXTURES / "dirty_youtube.vtt")
    texts = [c.text_primary for c in cues]
    assert all("<c>" not in t for t in texts)
    assert texts.count("Welcome to clip atlas demo") == 1
    assert texts.count("This line tests YouTube rolling captions") == 1
    assert texts.count("And deduplicates repeated rolling lines cleanly") == 1
    assert len(cues) == 4


def test_parse_subtitle_errors(tmp_path: Path) -> None:
    empty = tmp_path / "empty.srt"
    empty.write_bytes(b"   ")
    with pytest.raises(InputError):
        parse_subtitle_file(empty)
    with pytest.raises(InputError):
        parse_subtitle_file(tmp_path / "no_such.srt")


def test_media_probe_and_missing_ffprobe_error() -> None:
    ffprobe = _find_tool("ffprobe")
    res_vid = probe_media(FIXTURES / "sample_15s.mp4", ffprobe_bin=ffprobe)
    assert res_vid.has_video is True
    assert res_vid.duration_ms >= 14_000
    assert res_vid.fps is not None
    assert res_vid.fps > 0

    res_aud = probe_media(FIXTURES / "sample_3s.mp3", ffprobe_bin=ffprobe)
    assert res_aud.has_video is False
    assert res_aud.duration_ms >= 2_500

    with pytest.raises(ExternalToolError):
        probe_media(FIXTURES / "sample_15s.mp4", ffprobe_bin="nonexistent_ffprobe_xyz")


def test_analyze_video_static_fallback_audio_skip_and_budget_allocator() -> None:
    ffmpeg = _find_tool("ffmpeg")
    ffprobe = _find_tool("ffprobe")
    fps_mode = detect_ffmpeg_fps_mode(ffmpeg)
    assert fps_mode in (["-fps_mode", "vfr"], ["-vsync", "vfr"])

    # 1. 15s scene-switching MP4 + dirty GBK SRT
    bundle_15 = load_local_source(FIXTURES / "sample_15s.mp4", [FIXTURES / "dirty_sample.srt"])
    parsed_15 = ingest_bundle(bundle_15, ffprobe_bin=ffprobe)
    doc_15 = analyze_media(parsed_15, ffmpeg_bin=ffmpeg)
    assert doc_15.media_filename == "sample_15s.mp4"
    assert len(doc_15.chapters) >= 2
    assert len(doc_15.keyframes) >= 2

    # 2. Static 6s MP4 triggers uniform fallback keyframes
    bundle_st = load_local_source(FIXTURES / "static_6s.mp4", [FIXTURES / "dirty_youtube.vtt"])
    parsed_st = ingest_bundle(bundle_st, ffprobe_bin=ffprobe)
    doc_st = analyze_media(parsed_st, ffmpeg_bin=ffmpeg)
    assert len(doc_st.keyframes) >= 1

    # 3. MP3 skips keyframes cleanly
    bundle_mp3 = load_local_source(FIXTURES / "sample_3s.mp3", [FIXTURES / "dirty_youtube.vtt"])
    parsed_mp3 = ingest_bundle(bundle_mp3, ffprobe_bin=ffprobe)
    doc_mp3 = analyze_media(parsed_mp3, ffmpeg_bin=ffmpeg)
    assert doc_mp3.keyframes == []

    # 4. L0 embedded chapters inherited directly
    embedded = MediaBundle(
        source_kind=SourceKind.LOCAL_AUDIO,
        title="Embedded",
        duration_ms=10_000,
        embedded_chapters=[
            RawChapter(title="Opening", start_ms=0, end_ms=5000),
            RawChapter(title="Closing", start_ms=5000, end_ms=10000),
        ],
    )
    chs, _ = segment_chapters(ParsedMedia(bundle=embedded, cues=[]))
    assert [c.title for c in chs] == ["Opening", "Closing"]

    # 5. Tight budget triggers automatic downshift/thinning <= budget
    raw_frames: list[RawFrame] = []
    for i in range(6):
        img = Image.new("RGB", (640, 360), color=((i * 40) % 255, (i * 80) % 255, 120))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw_frames.append(
            RawFrame(
                timestamp_ms=i * 1000,
                chapter_id=0,
                image_bytes=buf.getvalue(),
                phash=f"{i:016x}",
            )
        )
    tight_budget = 6000
    allocated = allocate_keyframe_budget(raw_frames, tight_budget)
    total_bytes = sum(len(kf.webp_base64.encode("ascii")) for kf in allocated)
    assert total_bytes <= tight_budget
    assert compute_dynamic_frame_budget(2_450_000, 2_500_000) == 0


def test_texttiling_valley_embedded_cues_and_media_helpers() -> None:
    assert _parse_fps("30000/1001") == 29.97
    assert _parse_fps("25") == 25.0
    assert _parse_fps("0/0") is None
    assert _parse_fps("bad/val") is None
    assert _parse_fps("bad") is None

    extracted = _extract_chapters(
        [
            {"start_time": "0.0", "end_time": "5.5", "tags": {"title": "Intro"}},
            {"start_time": "5.5", "end_time": "12.0", "tags": {}},
            {"start_time": "bad", "end_time": "1.0"},
        ]
    )
    assert [c.title for c in extracted] == ["Intro", "Chapter 2"]

    # TextTiling semantic valley between two distinct topic blocks (no long pause)
    topic_a = [
        Cue(id=i, start_ms=i * 1000, end_ms=i * 1000 + 800, text_primary="python compiler syntax")
        for i in range(4)
    ]
    topic_b = [
        Cue(
            id=i + 4,
            start_ms=(i + 4) * 1000,
            end_ms=(i + 4) * 1000 + 800,
            text_primary="cooking recipe tomato soup",
        )
        for i in range(4)
    ]
    bundle = MediaBundle(source_kind=SourceKind.LOCAL_AUDIO, title="Mixed", duration_ms=9000)
    chs, cues_out = segment_chapters(ParsedMedia(bundle=bundle, cues=[*topic_a, *topic_b]))
    assert len(chs) >= 2
    assert len(cues_out) == 8

    # Embedded chapters with cues assigned across chapter spans
    emb_bundle = bundle.model_copy(update={"embedded_chapters": extracted})
    emb_chs, emb_cues = segment_chapters(ParsedMedia(bundle=emb_bundle, cues=[*topic_a, *topic_b]))
    assert len(emb_chs) == 2
    assert len(emb_cues) == 8
    assert emb_chs[0].cue_ids
    assert emb_chs[1].cue_ids
