from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
HERMES_FFMPEG_DIR = (
    Path.home() / "AppData" / "Local" / "hermes" / "tools" / "ffmpeg-9.0.1-win32-x64" / "bin"
)
GBK_SRT_CONTENT = (
    "2\n"
    "00:00:05,500 --> 00:00:03,000\n"
    "{\\an8}<b>\u7b2c\u4e8c\u53e5\u5012\u6302\u65f6\u95f4\u8f74</b> "
    "</script><img onerror=alert(1)>\n"
    "Second cue bilingual English\n\n"
    "1\n"
    "00:00:00,500 --> 00:00:02,500\n"
    "\u4f60\u597d\u4e16\u754c\uff0c\u8fd9\u662f GBK \u7f16\u7801\u6d4b\u8bd5\n"
    "Hello world GBK subtitle\n\n"
    "3\n"
    "00:00:10,500 --> 00:00:14,000\n"
    "\u7b2c\u4e09\u7ae0\u957f\u505c\u987f\u540e\u7684\u603b\u7ed3\u5185\u5bb9\n"
    "Chapter summary after pause\n"
)


def _find_ffmpeg() -> str | None:
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    exe = HERMES_FFMPEG_DIR / "ffmpeg.exe"
    return str(exe) if exe.is_file() else None


def _run_ffmpeg(cmd: list[str]) -> None:
    subprocess.run(
        cmd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _ensure_media_fixtures(ffmpeg: str) -> None:
    sample_15s = FIXTURES_DIR / "sample_15s.mp4"
    if not sample_15s.is_file():
        _run_ffmpeg(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=320x180:d=5,drawbox=x=20:y=20:w=120:h=80:color=white:t=fill",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=320x180:d=5,drawbox=x=160:y=60:w=120:h=80:color=yellow:t=fill",
                "-f",
                "lavfi",
                "-i",
                "color=c=green:s=320x180:d=5,drawbox=x=80:y=40:w=160:h=100:color=black:t=fill",
                "-filter_complex",
                "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
                "-map",
                "[v]",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "10",
                "-crf",
                "30",
                str(sample_15s),
            ]
        )

    static_6s = FIXTURES_DIR / "static_6s.mp4"
    if not static_6s.is_file():
        _run_ffmpeg(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=gray:s=320x180:d=6",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "5",
                "-crf",
                "32",
                str(static_6s),
            ]
        )

    sample_3s = FIXTURES_DIR / "sample_3s.mp3"
    if not sample_3s.is_file():
        _run_ffmpeg(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=3",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                str(sample_3s),
            ]
        )


@pytest.fixture(scope="session", autouse=True)
def ensure_golden_fixtures() -> None:
    """Materialize binary/GBK golden fixtures deterministically on clean CI checkouts."""
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    gbk_srt = FIXTURES_DIR / "dirty_sample.srt"
    if not gbk_srt.is_file():
        gbk_srt.write_bytes(GBK_SRT_CONTENT.encode("gbk"))
    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        _ensure_media_fixtures(ffmpeg)
