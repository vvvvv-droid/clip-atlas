from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from pydantic import ValidationError

from clip_atlas.analyze import (
    allocate_keyframe_budget,
    detect_ffmpeg_fps_mode,
    extract_keyframes,
    segment_chapters,
)
from clip_atlas.analyze.budget import RawFrame, _decode_rgb_base, _encode_pil_webp_uri
from clip_atlas.analyze.keyframes import (
    _assign_chapter_id,
    _dedupe_by_phash,
    _extract_single_frame,
    _fallback_uniform_frames,
    extract_scene_frames,
    resolve_ffmpeg,
)
from clip_atlas.analyze.segmenter import (
    _cosine_similarity,
    _derive_chapter_title,
    _tokenize_text,
)
from clip_atlas.errors import AuditError, ExternalToolError, InputError
from clip_atlas.ingest import decode_subtitle_bytes, ingest_bundle, parse_subtitle_file, probe_media
from clip_atlas.ingest.media import (
    MediaProbeResult,
    _extract_chapters,
    _extract_video_fps,
    _resolve_binary,
    _try_pair_dual_tracks,
)
from clip_atlas.ingest.subtitles import _merge_short_fragments
from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    Keyframe,
    MediaBundle,
    ParsedMedia,
    RawChapter,
    SourceKind,
)
from clip_atlas.sources import compute_bytes_fnv1a, compute_file_fingerprint

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"
VALID_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="
HERMES_FFMPEG_DIR = (
    Path.home() / "AppData" / "Local" / "hermes" / "tools" / "ffmpeg-9.0.1-win32-x64" / "bin"
)


def _find_ffmpeg() -> str:
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    exe = HERMES_FFMPEG_DIR / "ffmpeg.exe"
    return str(exe) if exe.is_file() else "ffmpeg"


def _make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (width, height), color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_sources_and_schema_remaining_branches(tmp_path: Path) -> None:
    with pytest.raises(InputError):
        compute_bytes_fnv1a(b"abc", file_size=-5)
    with pytest.raises(InputError):
        compute_file_fingerprint(tmp_path / "ghost.mp4")

    with pytest.raises(ValidationError):
        AtlasDocument(
            doc_id="0123456789abcdef",
            title="OrphanKf",
            source_kind=SourceKind.LOCAL_VIDEO,
            duration_ms=5000,
            chapters=[],
            keyframes=[Keyframe(id=0, timestamp_ms=100, chapter_id=0, webp_base64=VALID_WEBP)],
        )


def test_subtitles_boms_comments_fallbacks_and_corrupt_inputs(tmp_path: Path) -> None:
    utf8_bom = b"\xef\xbb\xbf1\n00:00:00,000 --> 00:00:01,000\nBOM UTF8\n"
    utf32_bom = "1\n00:00:00,000 --> 00:00:01,000\nBOM UTF32\n".encode("utf-32")
    assert "BOM UTF8" in decode_subtitle_bytes(utf8_bom)
    assert "BOM UTF32" in decode_subtitle_bytes(utf32_bom)

    with patch("clip_atlas.ingest.subtitles.charset_normalizer.from_bytes") as mock_cn:
        mock_cn.return_value.best.return_value = None
        assert decode_subtitle_bytes("中文兜底解码".encode("gb18030")) == "中文兜底解码"

    single = [Cue(id=0, start_ms=0, end_ms=1000, text_primary="only")]
    assert _merge_short_fragments(single) == single

    ass = tmp_path / "with_comments.ass"
    ass.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, "
        "MarginL, MarginR, MarginV, Effect, Text\n"
        "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Ignored comment\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,<b>   </b>\n"
        "Dialogue: 0,0:00:04.00,0:00:02.50,Default,,0,0,0,,Inverted ASS cue\n",
        encoding="utf-8",
    )
    cues, _ = parse_subtitle_file(ass)
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms) == (2500, 4000)

    corrupt = tmp_path / "garbage.unknown"
    corrupt.write_text("NOT A SUBTITLE FORMAT AT ALL", encoding="utf-8")
    with pytest.raises(InputError):
        parse_subtitle_file(corrupt)


def test_media_probe_error_paths_and_audio_only_mp4_downgrade(tmp_path: Path) -> None:
    assert _extract_chapters("invalid") == []
    ch_out = _extract_chapters(["bad", {"start_time": 0, "end_time": 2, "tags": {"title": 9}}])
    assert ch_out[0].title == "Chapter 2"
    assert _extract_video_fps("invalid") == (False, None)
    assert _extract_video_fps(["bad", {"codec_type": "audio"}]) == (False, None)
    py_bin = (
        Path(sys.executable).name if shutil.which(Path(sys.executable).name) else sys.executable
    )
    assert _resolve_binary(py_bin) != ""
    assert _try_pair_dual_tracks([], []) is None

    pri = [
        Cue(id=0, start_ms=5000, end_ms=6000, text_primary="主字幕一"),
        Cue(id=1, start_ms=8000, end_ms=9000, text_primary="主字幕二"),
    ]
    sec = [
        Cue(id=0, start_ms=500, end_ms=1000, text_primary="Early intro"),
        Cue(id=1, start_ms=5100, end_ms=6100, text_primary="Matched one"),
        Cue(id=2, start_ms=8050, end_ms=9050, text_primary="Matched two"),
    ]
    paired = _try_pair_dual_tracks(pri, sec)
    assert paired is not None
    assert len(paired) == 3

    fake_vid = tmp_path / "fake.mp4"
    fake_vid.write_bytes(b"00")
    with patch("clip_atlas.ingest.media.subprocess.run") as m_run:
        m_run.side_effect = subprocess.TimeoutExpired(cmd=["ffprobe"], timeout=30)
        with pytest.raises(ExternalToolError):
            probe_media(fake_vid, ffprobe_bin=str(fake_vid))

        m_run.side_effect = None
        m_run.return_value = subprocess.CompletedProcess(["ffprobe"], 1, "", "boom")
        with pytest.raises(ExternalToolError):
            probe_media(fake_vid, ffprobe_bin=str(fake_vid))

        m_run.return_value = subprocess.CompletedProcess(["ffprobe"], 0, "{bad-json", "")
        with pytest.raises(ExternalToolError):
            probe_media(fake_vid, ffprobe_bin=str(fake_vid))

        m_run.return_value = subprocess.CompletedProcess(
            ["ffprobe"],
            0,
            json.dumps({"format": {"duration": "N/A"}, "streams": [{"codec_type": "audio"}]}),
            "",
        )
        assert probe_media(fake_vid, ffprobe_bin=str(fake_vid)) == MediaProbeResult(
            duration_ms=0, fps=None, has_video=False, chapters=[]
        )

    with patch("clip_atlas.ingest.media.probe_media") as m_probe:
        m_probe.return_value = MediaProbeResult(duration_ms=3000, fps=None, has_video=False)
        b = MediaBundle(source_kind=SourceKind.LOCAL_VIDEO, title="Aud", media_path=str(fake_vid))
        assert ingest_bundle(b).bundle.source_kind == SourceKind.LOCAL_AUDIO


def test_segmenter_and_builder_edge_branches() -> None:
    assert "单" in _tokenize_text("单 word")
    assert _cosine_similarity(_tokenize_text(""), _tokenize_text("hello")) == 0.0
    assert _cosine_similarity(_tokenize_text("alpha beta gamma"), _tokenize_text("delta")) == 0.0
    assert _derive_chapter_title([], 2) == "Section 3"
    blank_cue = Cue(id=0, start_ms=0, end_ms=100, text_primary="   ")
    punct_cue = Cue(id=0, start_ms=0, end_ms=100, text_primary="...")
    assert _derive_chapter_title([blank_cue], 0) == "Section 1"
    assert _derive_chapter_title([punct_cue], 1) == "Section 2"

    empty_bundle = MediaBundle(source_kind=SourceKind.LOCAL_AUDIO, title="Silent", duration_ms=4000)
    chs, cues_out = segment_chapters(ParsedMedia(bundle=empty_bundle, cues=[]))
    assert len(chs) == 1
    assert cues_out == []

    gapped_bundle = MediaBundle(
        source_kind=SourceKind.LOCAL_AUDIO,
        title="Gapped",
        duration_ms=10_000,
        embedded_chapters=[
            RawChapter(title="Ch1", start_ms=2000, end_ms=4000),
            RawChapter(title="Ch2", start_ms=6000, end_ms=9000),
        ],
    )
    gap_cues = [
        Cue(id=0, start_ms=500, end_ms=1000, text_primary="pre-intro"),
        Cue(id=1, start_ms=5000, end_ms=5500, text_primary="mid-gap"),
    ]
    g_chs, _ = segment_chapters(ParsedMedia(bundle=gapped_bundle, cues=gap_cues))
    assert g_chs[0].cue_ids == [0, 1]

    with pytest.raises(AuditError):
        audit_html("<!DOCTYPE html><html><body></body></html>")
    with pytest.raises(AuditError):
        audit_html(
            '<!DOCTYPE html><html><body><script id="atlas-data" '
            'type="application/json">{bad}</script></body></html>'
        )
    generic_doc = AtlasDocument(
        doc_id="0123456789abcdef",
        title="Generic",
        source_kind=SourceKind.LOCAL_AUDIO,
        duration_ms=4000,
        chapters=[
            Chapter(id=0, title="Section 1", start_ms=0, end_ms=2000, cue_ids=[0]),
            Chapter(id=1, title="Chapter 2", start_ms=2000, end_ms=4000, cue_ids=[1]),
        ],
        cues=[
            Cue(id=0, start_ms=0, end_ms=2000, text_primary="a", chapter_id=0),
            Cue(id=1, start_ms=2000, end_ms=4000, text_primary="b", chapter_id=1),
        ],
    )
    with pytest.raises(AuditError):
        render_html(generic_doc)


def test_keyframes_and_budget_remaining_branches(tmp_path: Path) -> None:
    with pytest.raises(ExternalToolError):
        resolve_ffmpeg("nonexistent_ffmpeg_binary_999")

    fake_bin = tmp_path / "fake_ffmpeg.exe"
    fake_bin.write_bytes(b"00")
    with patch("clip_atlas.analyze.keyframes.subprocess.run") as m_run:
        m_run.side_effect = subprocess.TimeoutExpired(["ffmpeg"], 15)
        with pytest.raises(ExternalToolError):
            detect_ffmpeg_fps_mode(str(fake_bin))

        m_run.side_effect = None
        m_run.return_value = subprocess.CompletedProcess(
            ["ffmpeg"], 0, "ffmpeg version 4.4.2 Copyright\n", ""
        )
        assert detect_ffmpeg_fps_mode(str(fake_bin)) == ["-vsync", "vfr"]

        m_run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, "custom build\n", "")
        assert detect_ffmpeg_fps_mode(str(fake_bin)) == ["-fps_mode", "vfr"]

        m_run.side_effect = [
            subprocess.CompletedProcess(["ffmpeg"], 0, "ffmpeg version 7.0\n", ""),
            subprocess.TimeoutExpired(["ffmpeg"], 300),
        ]
        with pytest.raises(ExternalToolError):
            extract_scene_frames(fake_bin, ffmpeg_bin=str(fake_bin))

        m_run.side_effect = [
            subprocess.CompletedProcess(["ffmpeg"], 0, "ffmpeg version 7.0\n", ""),
            subprocess.CompletedProcess(["ffmpeg"], 1, "", "decode error"),
        ]
        with pytest.raises(ExternalToolError):
            extract_scene_frames(fake_bin, ffmpeg_bin=str(fake_bin))

        m_run.side_effect = subprocess.TimeoutExpired(["ffmpeg"], 60)
        with pytest.raises(ExternalToolError):
            _extract_single_frame(fake_bin, 1000, str(fake_bin))

        m_run.side_effect = None
        m_run.return_value = subprocess.CompletedProcess(["ffmpeg"], 1, "", "err")
        assert _fallback_uniform_frames(fake_bin, [], 8000, str(fake_bin)) == []

    png_bytes = _make_png(320, 180, (80, 120, 160))
    dup1 = RawFrame(timestamp_ms=0, chapter_id=0, image_bytes=png_bytes, phash="0000000000000000")
    dup2 = RawFrame(timestamp_ms=500, chapter_id=0, image_bytes=png_bytes, phash="0000000000000001")
    assert len(_dedupe_by_phash([dup1, dup2])) == 1
    assert _assign_chapter_id(1000, []) == 0
    gapped_chs = [
        Chapter(id=0, title="A", start_ms=0, end_ms=1000),
        Chapter(id=1, title="B", start_ms=5000, end_ms=8000),
    ]
    assert _assign_chapter_id(4200, gapped_chs) == 1

    base_png = _make_png(520, 300, (110, 150, 190))
    min_uri = _encode_pil_webp_uri(_decode_rgb_base(base_png), 240, 35)
    min_wire_cost = len(min_uri.encode("ascii")) + 160
    multi_anchors = [
        RawFrame(timestamp_ms=i * 1000, chapter_id=i, image_bytes=base_png, phash=f"{i:016x}")
        for i in range(4)
    ]
    assert len(allocate_keyframe_budget(multi_anchors, min_wire_cost * 2 + 10)) == 2
    assert len(allocate_keyframe_budget(multi_anchors, min_wire_cost + 10)) == 1

    ffmpeg = _find_ffmpeg()
    assert extract_keyframes(FIXTURES / "sample_15s.mp4", gapped_chs, 15_000, 0, ffmpeg) == []
    assert (
        len(extract_keyframes(FIXTURES / "sample_15s.mp4", gapped_chs, 15_000, 80_000, ffmpeg)) >= 2
    )


def test_search_precision_10k_perf_sla_and_guard_second_pass() -> None:
    search_js = (JS_DIR / "search.js").as_posix()
    script = (
        f"require({json.dumps(search_js)});"
        "const S = globalThis.ClipAtlas.search;"
        "const cues = [];"
        "for (let i = 0; i < 10000; i += 1) {"
        "  const p = i === 7777 ? 'Python 3.11 AI视频 v3.2版本' : '常规字幕片段 ' + String(i % 97);"
        "  const s = i === 4444 ? 'Chapter 3: 11 in C++' : 'Subtitle row ' + String(i % 89);"
        "  cues.push({ id: i, text_primary: p, text_secondary: s });"
        "}"
        "const idx = S.buildIndex(cues);"
        "const t0 = performance.now();"
        "let hits311 = [], hitsMixed = [];"
        "for (let r = 0; r < 200; r += 1) {"
        "  hits311 = S.searchIndex(idx, '3.11');"
        "  hitsMixed = S.searchIndex(idx, 'AI视频 v3.2版本');"
        "}"
        "const avgMs = (performance.now() - t0) / 400;"
        "console.log(JSON.stringify({ hits311, hitsMixed, avgMs }));"
    )
    proc = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    res = json.loads(proc.stdout.strip())
    assert res["hits311"] == [7777]
    assert res["hitsMixed"] == [7777]
    assert res["avgMs"] < 2.0

    many_cues = [
        Cue(
            id=i,
            start_ms=i * 1000,
            end_ms=i * 1000 + 850,
            text_primary="人工智能深度学习编译器架构优化"
            if (i // 50) % 2 == 0
            else "番茄浓汤烹饪食谱厨房技巧",
        )
        for i in range(3000)
    ]
    parsed = ParsedMedia(
        bundle=MediaBundle(source_kind=SourceKind.LOCAL_VIDEO, title="Perf", duration_ms=3_000_000),
        cues=many_cues,
    )
    start = time.perf_counter()
    chapters, _ = segment_chapters(parsed, scene_timestamps_ms=[50_000, 150_000, 250_000])
    assert len(chapters) >= 20
    assert (time.perf_counter() - start) * 1000 < 500.0

    spec = importlib.util.spec_from_file_location("guard_re", ROOT / "scripts" / "guard.py")
    assert spec is not None
    assert spec.loader is not None
    g_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g_mod)
    multiline_div_js = (
        '"use strict";\n'
        "((CA) => {\n"
        "  function ratio(total, count) { return total\n / count / 2; }\n"
        "  CA.r = ratio;\n"
        "})(typeof window !== 'undefined' ? (window.ClipAtlas = {}) "
        ": (globalThis.ClipAtlas = {}));\n"
    )
    assert g_mod.check_js_content("div.js", multiline_div_js, require_isomorphic_iife=True) == []
    with tempfile.TemporaryDirectory() as tmp:
        s_root = Path(tmp)
        inline_py = s_root / "bad_inline.py"
        inline_py.write_text("def f() -> int:\n    import math\n    return int(math.pi)\n", "utf-8")
        assert any("Inline import" in e for e in g_mod.check_py_source_file(inline_py, s_root))
