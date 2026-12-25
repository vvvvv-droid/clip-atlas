from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from pydantic import ValidationError

from clip_atlas.analyze import segment_chapters
from clip_atlas.analyze.budget import RawFrame, select_within_cap
from clip_atlas.analyze.frame_ops import build_scene_command, build_single_command
from clip_atlas.analyze.keyframes import extract_scene_frames, finalize_keyframes
from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.ingest.media import (
    _extract_stream_duration_ms,
    _parse_fps,
    _parse_tag_duration_ms,
    ingest_bundle,
    probe_media,
)
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.schema import (
    AtlasDocument,
    Chapter,
    Cue,
    MediaBundle,
    ParsedMedia,
    RawChapter,
    SourceKind,
)
from clip_atlas.sources import RssSourceOptions, rss, ytdlp
from clip_atlas.toolpath import resolve_safe_binary

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PUBLIC_DNS = [(0, 0, 0, "", ("93.184.216.34", 0))]


class _FakeResp(io.BytesIO):
    def __init__(self, url: str, data: bytes, headers: dict[str, str]) -> None:
        super().__init__(data)
        self._url = url
        self.headers = headers

    def geturl(self) -> str:
        return self._url


class _FakeOpener:
    def __init__(self, routes: dict[str, _FakeResp]) -> None:
        self.routes = routes

    def open(self, url: str, timeout: float) -> _FakeResp:
        assert timeout == 30
        return self.routes[url]


def test_rss_mime_params_priority_non_ascii_cl_recursion_and_lf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", lambda *_a, **_k: PUBLIC_DNS)
    assert rss._transcript_ext("text/vtt; charset=utf-8", "https://ex.com/cs") == ".vtt"
    assert rss._transcript_ext("application/json", "https://ex.com/captions.vtt") == ".json"
    assert rss._transcript_ext("application/x-subrip; charset=utf-8", "https://ex.com/s") == ".srt"
    assert rss._transcript_ext("", "https://ex.com/caps.vtt") == ".vtt"
    assert rss._transcript_ext("text/plain", "https://ex.com/noext") is None

    assert rss._exceeds_declared_limit("²", 100) is False
    assert rss._exceeds_declared_limit("0000", 100) is False
    assert rss._exceeds_declared_limit("9" * 5000, 100) is True
    assert rss._exceeds_declared_limit("100", 100) is False
    assert rss._exceeds_declared_limit("101", 100) is True

    url = "https://feeds.example.com/cl.xml"
    routes = {url: _FakeResp(url, b"ok-body", {"Content-Length": "²"})}
    monkeypatch.setattr(rss, "_build_opener", lambda: _FakeOpener(routes))
    assert rss.fetch_remote_bytes(url) == b"ok-body"

    deep = (b"[" * 5000) + (b"]" * 5000)
    with pytest.raises(InputError, match="Invalid transcript JSON"):
        rss.json_transcript_to_vtt(deep)

    # Save JSON transcript writes pure LF on disk + pipeline work_dir writes pure LF
    feed_url = "https://feeds.example.com/pod.xml"
    t_url = "https://feeds.example.com/t.json"
    xml = (
        "<?xml version='1.0'?><rss version='2.0' "
        "xmlns:podcast='https://podcastindex.org/namespace/1.0'><channel><item>"
        "<title>Ep</title>"
        f"<podcast:transcript url='{t_url}' type='application/json; charset=utf-8'/>"
        "</item></channel></rss>"
    ).encode()
    t_payload = json.dumps({"segments": [{"startTime": 0, "endTime": 2, "body": "Hi"}]}).encode()
    routes[feed_url] = _FakeResp(feed_url, xml, {})
    routes[t_url] = _FakeResp(t_url, t_payload, {})
    bundle = rss.load_rss_source(RssSourceOptions(feed_url, tmp_path / "rss"))
    vtt_raw = Path(bundle.subtitle_paths[0]).read_bytes()
    assert b"\r\n" not in vtt_raw

    work = tmp_path / "work"
    out_html = tmp_path / "out.html"
    run_build_pipeline(
        BuildOptions(
            subtitle_paths=[FIXTURES / "dirty_youtube.vtt"],
            output_path=out_html,
            work_dir=work,
            title="LF Check",
        )
    )
    for name in ("source.json", "parsed.json", "atlas.json"):
        assert b"\r\n" not in (work / name).read_bytes()


def test_open_chapter_backfill_fps_rounding_stream_duration_and_recursion(tmp_path: Path) -> None:
    # 1. _parse_fps rounds tiny ratios to None instead of 0.0
    assert _parse_fps("1/30000") is None
    assert _parse_fps("0.00001") is None
    assert _parse_fps("1/1000") == 0.001

    # 2. Stream duration & MKV/WebM tags.DURATION fallback
    assert _parse_tag_duration_ms(123) == 0
    assert _parse_tag_duration_ms("12:34") == 0
    assert _parse_tag_duration_ms("aa:00:01") == 0
    assert _parse_tag_duration_ms("-1:00:01") == 0
    assert _parse_tag_duration_ms("00:01:30.500") == 90_500
    assert _extract_stream_duration_ms("bad") == 0
    assert (
        _extract_stream_duration_ms(
            [
                "junk",
                {"duration": "N/A", "tags": "not-dict"},
                {"duration": "N/A", "tags": {"DURATION": "00:00:15.250"}},
                {"duration": "20.5"},
            ]
        )
        == 20_500
    )

    # 3. probe_media uses -v error, uses stream duration fallback, handles deep JSON RecursionError
    deep_json = ("[" * 5000) + ("]" * 5000)
    fake_vid = tmp_path / "vid.mkv"
    fake_vid.write_bytes(b"00")
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if len(seen_cmds) == 1:
            return subprocess.CompletedProcess(cmd, 0, deep_json, "")
        payload = {
            "format": {"duration": "N/A"},
            "streams": [{"codec_type": "video", "tags": {"DURATION": "00:00:12.000"}}],
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    with (
        patch("clip_atlas.ingest.media._resolve_binary", return_value="ffprobe"),
        patch("clip_atlas.ingest.media.subprocess.run", side_effect=fake_run),
    ):
        with pytest.raises(ExternalToolError, match="invalid JSON"):
            probe_media(fake_vid)
        probed = probe_media(fake_vid)
    assert "-v" in seen_cmds[0]
    assert seen_cmds[0][seen_cmds[0].index("-v") + 1] == "error"
    assert probed.duration_ms == 12_000

    # yt-dlp RecursionError -> ExternalToolError
    deep_proc = subprocess.CompletedProcess(["yt-dlp"], 0, deep_json, "")
    with (
        patch("clip_atlas.sources.ytdlp.subprocess.run", return_value=deep_proc),
        pytest.raises(ExternalToolError, match="invalid JSON"),
    ):
        ytdlp._run_ytdlp(["yt-dlp"])


def test_open_chapter_end_backfill_on_inferred_cue_duration(tmp_path: Path) -> None:
    srt = tmp_path / "open.srt"
    srt.write_text("1\n00:02:05,000 --> 00:02:10,000\nLate cue\n", "utf-8")
    open_bundle = MediaBundle(
        source_kind=SourceKind.PODCAST_RSS,
        title="Open",
        duration_ms=0,
        subtitle_paths=[str(srt)],
        embedded_chapters=[
            RawChapter(title="Intro", start_ms=0, end_ms=120_000),
            RawChapter(title="Talk", start_ms=120_000, end_ms=120_000),
        ],
    )
    parsed_open = ingest_bundle(open_bundle)
    assert parsed_open.bundle.duration_ms == 130_000
    assert parsed_open.bundle.embedded_chapters[-1].end_ms == 130_000

    closed_bundle = open_bundle.model_copy(
        update={
            "embedded_chapters": [
                RawChapter(title="Intro", start_ms=0, end_ms=60_000),
                RawChapter(title="Talk", start_ms=60_000, end_ms=90_000),
            ]
        }
    )
    assert ingest_bundle(closed_bundle).bundle.embedded_chapters[-1].end_ms == 90_000


def test_segmenter_pause_keyframes_anchor_dedup_select_cap_and_scene_flags(
    tmp_path: Path,
) -> None:
    # 1. long_pause respects MIN_CHAPTER_CUES (2 cues w/ 4s gap stay 1 chapter)
    two_cues = [
        Cue(id=0, start_ms=0, end_ms=1000, text_primary="Intro"),
        Cue(id=1, start_ms=5000, end_ms=6000, text_primary="Body"),
    ]
    bundle = MediaBundle(source_kind=SourceKind.LOCAL_AUDIO, title="Pause", duration_ms=6000)
    chs_two, _ = segment_chapters(ParsedMedia(bundle=bundle, cues=two_cues))
    assert len(chs_two) == 1

    # 2. select_within_cap always sorts even when len <= MAX_KEYFRAMES
    unsorted = [
        RawFrame(timestamp_ms=5000, chapter_id=0, image_bytes=b"", phash="0" * 16),
        RawFrame(timestamp_ms=1000, chapter_id=0, image_bytes=b"", phash="f" * 16),
    ]
    assert [f.timestamp_ms for f in select_within_cap(unsorted)] == [1000, 5000]

    # 3. 2nd-round pHash preserves >=1 anchor frame per chapter even on uniform gray video
    gray_buf = io.BytesIO()
    Image.new("RGB", (64, 36), color=(128, 128, 128)).save(gray_buf, format="PNG")
    gray_png = gray_buf.getvalue()
    chs = [
        Chapter(id=0, title="Ch A", start_ms=0, end_ms=35_000, cue_ids=[0]),
        Chapter(id=1, title="Ch B", start_ms=35_000, end_ms=70_000, cue_ids=[1]),
    ]
    fb_frames = [
        RawFrame(timestamp_ms=4000, chapter_id=0, image_bytes=gray_png, phash="0" * 16),
        RawFrame(timestamp_ms=17_500, chapter_id=0, image_bytes=gray_png, phash="0" * 16),
        RawFrame(timestamp_ms=39_000, chapter_id=1, image_bytes=gray_png, phash="0" * 16),
        RawFrame(timestamp_ms=52_500, chapter_id=1, image_bytes=gray_png, phash="0" * 16),
    ]
    with patch("clip_atlas.analyze.keyframes._fallback_uniform_frames", return_value=fb_frames):
        kept = finalize_keyframes([], tmp_path / "gray.mp4", chs, 70_000)
    assert [f.chapter_id for f in kept] == [0, 1]

    # 4. Scene command includes -nostats -nostdin (no -loglevel error); real sample_15s parity
    sc_cmd = build_scene_command("ffmpeg", tmp_path / "v.mp4", ["-fps_mode", "vfr"], "f_%04d.png")
    assert "-nostdin" in sc_cmd
    assert "-nostats" in sc_cmd
    assert "-loglevel" not in sc_cmd
    sg_cmd = build_single_command("ffmpeg", tmp_path / "v.mp4", 1.5, tmp_path / "s.png")
    assert "-nostdin" in sg_cmd
    ffmpeg_exe = shutil.which("ffmpeg")
    if ffmpeg_exe:
        real_frames = extract_scene_frames(FIXTURES / "sample_15s.mp4", ffmpeg_bin=ffmpeg_exe)
        assert len(real_frames) >= 2
        assert real_frames[0].timestamp_ms <= real_frames[-1].timestamp_ms


def test_toolpath_cwd_hijack_protection_and_all_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd_dir = tmp_path / "work"
    bin_dir = tmp_path / "real_bin"
    cwd_dir.mkdir()
    bin_dir.mkdir()
    (cwd_dir / "ffprobe.exe").write_bytes(b"evil")
    real_exe = bin_dir / "ffprobe.exe"
    real_exe.write_bytes(b"real")
    monkeypatch.chdir(cwd_dir)

    # 1. Explicit path: existing vs missing
    assert resolve_safe_binary(str(real_exe)) == str(real_exe)
    assert resolve_safe_binary(str(bin_dir / "missing.exe")) is None

    # 2. CWD-shadowed hit rejected -> falls back to explicit PATH dir (skipping empty & ".")
    monkeypatch.setenv("PATH", f"{os.pathsep}.{os.pathsep}{bin_dir}")

    def fake_which_recover(cmd: str, *, path: str | None = None) -> str | None:
        if path is None and cmd == "ffprobe":
            return str(cwd_dir / "ffprobe.exe")
        if cmd == str(bin_dir / "ffprobe"):
            return str(real_exe)
        return None

    assert resolve_safe_binary("ffprobe", which_fn=fake_which_recover) == str(real_exe)

    # 3. CWD-shadowed hit with no explicit PATH match falls through to venv sibling
    sibling_exe = str(Path(sys.executable).resolve().parent / "ffprobe")

    def fake_which_sibling(cmd: str, *, path: str | None = None) -> str | None:
        if path is None and cmd == "ffprobe":
            return str(cwd_dir / "ffprobe.exe")
        if path == str(Path(sys.executable).resolve().parent):
            return sibling_exe
        return None

    assert resolve_safe_binary("ffprobe", which_fn=fake_which_sibling) == sibling_exe

    # 4. Sibling hit also CWD-shadowed -> returns None
    def fake_which_all_cwd(cmd: str, *, path: str | None = None) -> str | None:
        _ = cmd
        return str(cwd_dir / "ffprobe.exe") if path is not None else None

    assert resolve_safe_binary("ffprobe", which_fn=fake_which_all_cwd) is None


def test_atlas_document_cue_monotonicity_membership_and_snapshot_lock() -> None:
    base = {
        "doc_id": "0123456789abcdef",
        "title": "Schema Contract",
        "source_kind": SourceKind.LOCAL_AUDIO,
        "duration_ms": 10_000,
    }
    # Non-monotonic cues rejected
    with pytest.raises(ValidationError, match="Non-monotonic cues"):
        AtlasDocument(
            **base,
            chapters=[Chapter(id=0, title="All", start_ms=0, end_ms=10_000, cue_ids=[0, 1])],
            cues=[
                Cue(id=0, start_ms=4000, end_ms=5000, text_primary="Late", chapter_id=0),
                Cue(id=1, start_ms=1000, end_ms=2000, text_primary="Early", chapter_id=0),
            ],
        )
    # Duplicate cue_id across chapters rejected
    with pytest.raises(ValidationError, match="Duplicate cue_id=0"):
        AtlasDocument(
            **base,
            chapters=[
                Chapter(id=0, title="A", start_ms=0, end_ms=5000, cue_ids=[0]),
                Chapter(id=1, title="B", start_ms=5000, end_ms=10_000, cue_ids=[0]),
            ],
            cues=[Cue(id=0, start_ms=1000, end_ms=2000, text_primary="A", chapter_id=0)],
        )
    # Mismatched chapter ownership rejected
    with pytest.raises(ValidationError, match="owned by chapter 1"):
        AtlasDocument(
            **base,
            chapters=[
                Chapter(id=0, title="A", start_ms=0, end_ms=5000, cue_ids=[0]),
                Chapter(id=1, title="B", start_ms=5000, end_ms=10_000, cue_ids=[]),
            ],
            cues=[Cue(id=0, start_ms=6000, end_ms=7000, text_primary="B", chapter_id=1)],
        )
    # Frozen JSON schema snapshot untouched
    snap = json.loads((FIXTURES / "atlas_schema.snapshot.json").read_text(encoding="utf-8"))
    assert AtlasDocument.model_json_schema() == snap
