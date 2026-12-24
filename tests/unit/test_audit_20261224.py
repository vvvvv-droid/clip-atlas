from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from clip_atlas import sources
from clip_atlas.analyze.keyframes import resolve_ffmpeg
from clip_atlas.errors import ExternalToolError
from clip_atlas.ingest.media import _parse_duration_ms, _resolve_binary
from clip_atlas.schema import MAX_DURATION_MS
from clip_atlas.sources import WebSourceOptions, rss, ytdlp

PUBLIC_ADDRINFO = [(0, 0, 0, "", ("93.184.216.34", 0))]
OVERFLOW_SECONDS = (1e308, "1e308", 1e20, "1e20")


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "clip_atlas.sources.ytdlp.socket.getaddrinfo", lambda *_a, **_k: PUBLIC_ADDRINFO
    )


def test_seconds_to_ms_rejects_overflowing_and_overlong_durations() -> None:
    for raw in OVERFLOW_SECONDS:
        assert ytdlp.seconds_to_ms(raw) is None
    assert ytdlp.seconds_to_ms(3_600_000) == 3_600_000_000
    assert ytdlp.seconds_to_ms(3_600_001) is None
    chapters = ytdlp.chapters_from_dicts(
        [{"start_time": "1e308", "end_time": 2, "title": "Boom"}, {"start_time": 1, "title": "Ok"}],
        ("start_time", "end_time"),
        5_000,
    )
    assert [(ch.title, ch.start_ms) for ch in chapters] == [("Ok", 1000)]


def test_rss_duration_and_transcript_survive_overflowing_timestamps() -> None:
    assert rss.parse_itunes_duration("1e308") == 0
    assert rss.parse_itunes_duration("1001:00:00") == 0
    assert rss.parse_itunes_duration("1:02:03") == 3_723_000
    overflowing = b'{"segments":[{"startTime":1e308,"endTime":2,"body":"skip me"}]}'
    mixed = (
        b'{"segments":[{"startTime":1e308,"body":"skip"},'
        b'{"startTime":1.5,"endTime":2.5,"body":"keep"}]}'
    )
    assert rss.json_transcript_to_vtt(overflowing) is None
    vtt = rss.json_transcript_to_vtt(mixed)
    assert vtt is not None
    assert "keep" in vtt
    assert "skip" not in vtt


@pytest.mark.parametrize(
    "bad_id", ["../escape", "..\\escape", "a/b", "a\\b", ".", "..", "  ", "x\x00y"]
)
def test_load_web_source_rejects_path_traversal_video_id(tmp_path: Path, bad_id: str) -> None:
    payload = {"id": bad_id, "title": "Bad", "duration": 12}

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 120
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    with (
        patch("clip_atlas.sources.ytdlp.shutil.which", return_value="/bin/yt-dlp"),
        patch("clip_atlas.sources.ytdlp.subprocess.run", runner),
        pytest.raises(ExternalToolError, match="unsafe video id"),
    ):
        sources.load_web_source(
            WebSourceOptions("https://v.ex/w", tmp_path / bad_id.encode().hex())
        )


def test_load_web_source_clamps_overflowing_yt_dlp_duration(tmp_path: Path) -> None:
    payload = {
        "id": "safeid",
        "title": "Overflow",
        "duration": "1e308",
        "chapters": [{"start_time": "1e308", "title": "Bad"}, {"start_time": 0, "title": "Intro"}],
    }
    (tmp_path / "safeid.en.vtt").write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n", encoding="utf-8"
    )

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["encoding"] == "utf-8"
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    with (
        patch("clip_atlas.sources.ytdlp.shutil.which", return_value="/bin/yt-dlp"),
        patch("clip_atlas.sources.ytdlp.subprocess.run", runner),
    ):
        bundle = sources.load_web_source(WebSourceOptions("https://v.ex/w", tmp_path))
    assert bundle.duration_ms == 0
    assert [ch.title for ch in bundle.embedded_chapters] == ["Intro"]


def test_max_duration_ms_is_schema_ssot() -> None:
    over_seconds = (MAX_DURATION_MS / 1000) + 1
    assert MAX_DURATION_MS == 3_600_000_000
    assert ytdlp.seconds_to_ms(MAX_DURATION_MS / 1000) == MAX_DURATION_MS
    assert ytdlp.seconds_to_ms(over_seconds) is None
    assert rss.parse_itunes_duration(str(int(over_seconds))) == 0
    assert _parse_duration_ms(over_seconds) == 0


def test_ffmpeg_and_ffprobe_resolve_from_interpreter_sibling_dir() -> None:
    sibling = str(Path(sys.executable).resolve().parent)

    def fake_which(name: str, path: str | None = None) -> str | None:
        if path == sibling and name in {"ffmpeg", "ffprobe"}:
            return str(Path(path) / name)
        return None

    with (
        patch("clip_atlas.analyze.keyframes.shutil.which", side_effect=fake_which),
        patch("clip_atlas.ingest.media.shutil.which", side_effect=fake_which),
    ):
        assert resolve_ffmpeg("ffmpeg") == str(Path(sibling) / "ffmpeg")
        assert _resolve_binary("ffprobe") == str(Path(sibling) / "ffprobe")
