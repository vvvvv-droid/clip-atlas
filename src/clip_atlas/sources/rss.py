from __future__ import annotations

import http.client
import json
import logging
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol
from urllib.parse import urlsplit

import feedparser
from typing_extensions import override

from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.schema import MAX_DURATION_MS, MediaBundle, RawChapter, SourceKind
from clip_atlas.sources.ytdlp import (
    chapters_from_dicts,
    optional_http_url,
    seconds_to_ms,
    validate_http_url,
)

logger = logging.getLogger(__name__)

MAX_REMOTE_BYTES = 10_485_760
HTTP_TIMEOUT_SEC = 30
READ_CHUNK_BYTES = 65_536
USER_AGENT = "clip-atlas/0.1 (offline podcast indexer)"
MAX_DURATION_PARTS = 3
DEFAULT_CUE_MS = 1000
RSS_CHAPTER_KEYS = ("startTime", "endTime")
MIME_EXT_MAP: dict[str, str] = {
    "text/vtt": ".vtt",
    "application/x-subrip": ".srt",
    "application/srt": ".srt",
    "text/srt": ".srt",
    "application/json": ".json",
}
TRANSCRIPT_SUFFIXES: tuple[str, ...] = (".vtt", ".srt", ".json")
TRANSCRIPT_STEM = "rss_transcript"


class _Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


@dataclass(frozen=True)
class RssSourceOptions:
    """Inputs for the Podcasting 2.0 RSS adapter."""

    feed_url: str
    work_dir: Path
    episode_index: int = 0
    title: str | None = None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects to non-http(s), local, or private targets before following them."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        safe_url = validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, safe_url)


def _build_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    opener.addheaders = [("User-Agent", USER_AGENT)]
    return opener


def _read_capped(resp: _Readable, limit: int, url: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := resp.read(min(READ_CHUNK_BYTES, limit - total + 1)):
        total += len(chunk)
        if total > limit:
            raise InputError(f"Remote resource exceeds {limit} byte cap: {url}")
        chunks.append(chunk)
    return b"".join(chunks)


def _exceeds_declared_limit(declared: str, limit: int) -> bool:
    if not (declared.isascii() and declared.isdigit()):
        return False
    stripped = declared.lstrip("0") or "0"
    return len(stripped) > len(str(limit)) or int(stripped) > limit


def fetch_remote_bytes(url: str, limit: int = MAX_REMOTE_BYTES) -> bytes:
    """GET a public http(s) URL with redirect validation and a hard streaming byte cap."""
    safe_url = validate_http_url(url)
    try:
        with _build_opener().open(safe_url, timeout=HTTP_TIMEOUT_SEC) as resp:
            validate_http_url(str(resp.geturl()))
            declared = str(resp.headers.get("Content-Length") or "").strip()
            if _exceeds_declared_limit(declared, limit):
                raise InputError(f"Remote resource declares {declared} bytes (> {limit}): {url}")
            return _read_capped(resp, limit, safe_url)
    except (OSError, http.client.HTTPException) as exc:
        raise ExternalToolError(f"HTTP fetch failed for {safe_url}: {exc}") from exc


def parse_itunes_duration(raw: object) -> int:
    """Parse itunes:duration (HH:MM:SS, MM:SS, or seconds) into ms; 0 when unparseable."""
    parts = str(raw).strip().split(":")
    if len(parts) > MAX_DURATION_PARTS:
        return 0
    total_ms = 0
    for part in parts:
        part_ms = seconds_to_ms(part)
        if part_ms is None:
            return 0
        total_ms = total_ms * 60 + part_ms
    return total_ms if total_ms <= MAX_DURATION_MS else 0


def _load_json(raw: bytes, label: str) -> object:
    try:
        payload: object = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InputError(f"Invalid {label} JSON: {exc}") from exc
    return payload


def _tag_attr(entry: dict[str, object], tag: str, attr: str) -> str:
    node = entry.get(tag)
    value = node.get(attr) if isinstance(node, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _fetch_chapters(entry: dict[str, object], duration_ms: int) -> list[RawChapter]:
    url = _tag_attr(entry, "podcast_chapters", "url")
    if not url:
        return []
    payload = _load_json(fetch_remote_bytes(url), "chapters")
    items = payload.get("chapters") if isinstance(payload, dict) else None
    return chapters_from_dicts(items, RSS_CHAPTER_KEYS, duration_ms)


def _vtt_timestamp(ms: int) -> str:
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _segment_to_vtt(segment: object) -> str | None:
    if not isinstance(segment, dict):
        return None
    start_ms = seconds_to_ms(segment.get("startTime"))
    body = segment.get("body")
    if start_ms is None or not isinstance(body, str):
        return None
    text = " ".join(body.replace("-->", "->").split())
    if not text:
        return None
    end_ms = seconds_to_ms(segment.get("endTime"))
    if end_ms is None or end_ms <= start_ms:
        end_ms = start_ms + DEFAULT_CUE_MS
    return f"{_vtt_timestamp(start_ms)} --> {_vtt_timestamp(end_ms)}\n{text}"


def json_transcript_to_vtt(raw: bytes) -> str | None:
    """Convert a Podcasting 2.0 JSON transcript ({segments: [...]}) into clean WebVTT text."""
    payload = _load_json(raw, "transcript")
    segments = payload.get("segments") if isinstance(payload, dict) else None
    if not isinstance(segments, list):
        return None
    blocks = [block for seg in segments if (block := _segment_to_vtt(seg)) is not None]
    if not blocks:
        return None
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n"


def _transcript_ext(mime: str, url: str) -> str | None:
    media_type = mime.split(";", 1)[0].strip().lower()
    if media_type in MIME_EXT_MAP:
        return MIME_EXT_MAP[media_type]
    path = urlsplit(url).path.lower()
    for ext in TRANSCRIPT_SUFFIXES:
        if path.endswith(ext):
            return ext
    return None


def _save_transcript(entry: dict[str, object], work_dir: Path) -> Path | None:
    raw_url = _tag_attr(entry, "podcast_transcript", "url")
    if not raw_url:
        return None
    url = validate_http_url(raw_url)
    ext = _transcript_ext(_tag_attr(entry, "podcast_transcript", "type").lower(), url)
    if ext is None:
        logger.warning("Skipping unsupported podcast transcript format: %s", url)
        return None
    raw = fetch_remote_bytes(url)
    if ext != ".json":
        target = work_dir / f"{TRANSCRIPT_STEM}{ext}"
        target.write_bytes(raw)
        return target.resolve()
    vtt_text = json_transcript_to_vtt(raw)
    if vtt_text is None:
        return None
    target = work_dir / f"{TRANSCRIPT_STEM}.vtt"
    target.write_text(vtt_text, encoding="utf-8", newline="\n")
    return target.resolve()


def _episode_media_url(entry: dict[str, object]) -> str | None:
    links = entry.get("links")
    candidates: list[object] = [
        link.get("href")
        for link in (links if isinstance(links, list) else [])
        if isinstance(link, dict) and link.get("rel") == "enclosure"
    ]
    candidates.append(entry.get("link"))
    for candidate in candidates:
        safe = optional_http_url(candidate)
        if safe is not None:
            return safe
    return None


def _select_entry(raw_feed: bytes, episode_index: int) -> dict[str, object]:
    parsed = feedparser.parse(raw_feed)
    raw_entries = parsed.get("entries")
    entries = [
        {str(k): v for k, v in item.items()}
        for item in (raw_entries if isinstance(raw_entries, list) else [])
        if isinstance(item, dict)
    ]
    if not entries:
        raise InputError("RSS feed contains no episodes.")
    if episode_index >= len(entries):
        raise InputError(f"Episode index {episode_index} out of range (feed has {len(entries)}).")
    return entries[episode_index]


def load_rss_source(options: RssSourceOptions) -> MediaBundle:
    """Stage 1 adapter: Podcasting 2.0 RSS episode -> MediaBundle (chapters + transcript)."""
    feed_url = validate_http_url(options.feed_url)
    if options.episode_index < 0:
        raise InputError(f"Episode index must be >= 0, got {options.episode_index}.")
    entry = _select_entry(fetch_remote_bytes(feed_url), options.episode_index)
    options.work_dir.mkdir(parents=True, exist_ok=True)
    duration_ms = parse_itunes_duration(entry.get("itunes_duration"))
    chapters = _fetch_chapters(entry, duration_ms)
    transcript = _save_transcript(entry, options.work_dir)
    raw_title = entry.get("title")
    episode_title = raw_title.strip() if isinstance(raw_title, str) else ""
    image = entry.get("image")
    logger.info("Loaded RSS episode %d transcript=%s", options.episode_index, bool(transcript))
    return MediaBundle(
        source_kind=SourceKind.PODCAST_RSS,
        title=(options.title or "").strip() or episode_title or "Podcast episode",
        duration_ms=duration_ms,
        source_url=_episode_media_url(entry) or feed_url,
        subtitle_paths=[str(transcript)] if transcript is not None else [],
        embedded_chapters=chapters,
        thumbnail_url=optional_http_url(image.get("href") if isinstance(image, dict) else None),
    )
