from __future__ import annotations


class ClipAtlasError(Exception):
    """Base error for all clip-atlas failures."""

    exit_code: int = 1


class InputError(ClipAtlasError):
    """Invalid user input, missing files, or unparseable subtitles."""

    exit_code: int = 2


class ExternalToolError(ClipAtlasError):
    """Missing, timed-out, or failing external binary (ffmpeg/ffprobe/yt-dlp)."""

    exit_code: int = 3


class AuditError(ClipAtlasError):
    """Generated HTML failed clip-atlas audit quality gates."""

    exit_code: int = 4
