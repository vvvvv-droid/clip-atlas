from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from clip_atlas import schema
from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.schema import SUBTITLE_EXTS, MediaBundle, MediaFingerprint, RawChapter, SourceKind
from clip_atlas.sources.local import AUDIO_EXTS, VIDEO_EXTS, compute_file_fingerprint

logger = logging.getLogger(__name__)

YTDLP_TIMEOUT_SEC = 120
ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
DEFAULT_SUB_LANGS: tuple[str, ...] = ("zh", "en")
SUB_LANG_VARIANTS: dict[str, tuple[str, ...]] = {
    "zh": ("zh", "zh-Hans", "zh-Hant", "zh-CN", "zh-TW"),
    "en": ("en", "en-orig", "en-US", "en-GB"),
}
LANG_SEPARATORS = ("-", "_")
WEB_CHAPTER_KEYS = ("start_time", "end_time")
MAX_CONTROL_CODEPOINT = 0x20
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS
MAX_MEDIA_FILESIZE = "2G"  # yt-dlp --max-filesize; subtitles use MAX_SUBTITLE_BYTES
MAX_SUBTITLE_BYTES = 10_485_760
NUMERIC_HOST_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*$")


@dataclass(frozen=True)
class WebSourceOptions:
    """Inputs for the yt-dlp web video adapter (frozen to keep call signatures small)."""

    url: str
    work_dir: Path
    download: bool = False
    title: str | None = None
    sub_langs: tuple[str, ...] = DEFAULT_SUB_LANGS
    ytdlp_bin: str = "yt-dlp"


def _resolves_to_public_addresses(host: str) -> bool:
    """True only if DNS resolves ``host`` and every address is globally routable.

    Fail-closed: resolution errors, empty answers, and unparseable addresses
    return False, so a name resolving to loopback, RFC 1918, or link-local
    (e.g. 169.254.169.254 cloud metadata) is rejected despite looking public.
    """
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return False
        if not addr.is_global:
            return False
    return bool(infos)


def _is_private_host(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    if not lowered or lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(lowered)
    except ValueError:
        if ":" in lowered or "%" in lowered or NUMERIC_HOST_RE.fullmatch(lowered) is not None:
            return True
        return not _resolves_to_public_addresses(lowered)
    return not addr.is_global


def validate_http_url(url: str) -> str:
    """Return the stripped URL if it is a public http(s) URL, else raise InputError.

    Non-IP hostnames are DNS-resolved and rejected unless every address is
    globally routable. Residual risk (TOCTOU / DNS rebinding): urllib/yt-dlp
    re-resolve at connect time, so attacker DNS with a tiny TTL could swap in
    a private address after this check; fully closing that needs connecting
    to a pinned pre-validated address (Host/SNI preserved), which no caller
    does today. This stops the straightforward feed/redirect SSRF.
    """
    candidate = url.strip()
    if any(ord(ch) <= MAX_CONTROL_CODEPOINT for ch in candidate):
        raise InputError(f"URL contains whitespace or control characters: {candidate!r}")
    try:
        parts = urlsplit(candidate)
        host = parts.hostname or ""
    except ValueError as exc:
        raise InputError(f"Malformed URL: {candidate!r} ({exc})") from exc
    if parts.scheme.lower() not in ALLOWED_URL_SCHEMES:
        raise InputError(f"Only http:// and https:// URLs are allowed, got: {candidate!r}")
    if _is_private_host(host):
        raise InputError(f"URL host is empty, local, or private: {candidate!r}")
    return candidate


def seconds_to_ms(value: object) -> int | None:
    """Convert a non-negative finite seconds value (number or numeric string) to ms."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    scaled = seconds * 1000
    if not math.isfinite(scaled) or scaled > schema.MAX_DURATION_MS:
        return None
    return round(scaled)


def build_raw_chapters(
    items: list[tuple[str, int, int | None]], duration_ms: int
) -> list[RawChapter]:
    """Resolve open-ended (start, end|None) chapter tuples into ordered RawChapters."""
    ordered = sorted(items, key=lambda item: item[1])
    chapters: list[RawChapter] = []
    for idx, (title, start_ms, end_ms) in enumerate(ordered):
        next_start = ordered[idx + 1][1] if idx + 1 < len(ordered) else None
        fallback = next_start if next_start is not None else duration_ms
        resolved_end = end_ms if end_ms is not None else fallback
        label = title.strip() or f"Chapter {idx + 1}"
        chapters.append(
            RawChapter(title=label, start_ms=start_ms, end_ms=max(start_ms, resolved_end))
        )
    return chapters


def _resolve_ytdlp(name: str) -> str:
    exe = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).resolve().parent))
    if not exe:
        raise ExternalToolError(f"Required external binary '{name}' was not found on PATH.")
    return exe


def _expand_sub_langs(sub_langs: tuple[str, ...]) -> str:
    expanded: list[str] = []
    for lang in sub_langs:
        expanded.extend(SUB_LANG_VARIANTS.get(lang.lower(), (lang, f"{lang}-orig")))
    return ",".join(dict.fromkeys(expanded))


def _build_command(
    exe: str, options: WebSourceOptions, url: str, auto_langs: list[str] | None = None
) -> list[str]:
    sub_flag = "--write-auto-subs" if auto_langs else "--write-subs"
    langs = ",".join(auto_langs) if auto_langs else _expand_sub_langs(options.sub_langs)
    cmd = [
        exe,
        "--dump-single-json",
        "--no-simulate",
        "--no-playlist",
        "--no-progress",
        "--no-warnings",
        sub_flag,
        "--sub-langs",
        langs,
        "--sub-format",
        "vtt/srt/best",
        "--max-filesize",
        MAX_MEDIA_FILESIZE,
        "--paths",
        str(options.work_dir),
        "--output",
        "%(id)s.%(ext)s",
    ]
    if auto_langs or not options.download:
        cmd.append("--skip-download")
    return [*cmd, "--", url]


def _pick_auto_sub_langs(info: dict[str, object], sub_langs: tuple[str, ...]) -> list[str]:
    auto_caps = info.get("automatic_captions")
    if not isinstance(auto_caps, dict):
        return []
    avail = {str(key).lower(): str(key) for key in auto_caps}
    picked: list[str] = []
    for lang in sub_langs:
        variants = SUB_LANG_VARIANTS.get(lang.lower(), (lang, f"{lang}-orig"))
        match = next((avail[v.lower()] for v in variants if v.lower() in avail), None)
        if match and match not in picked:
            picked.append(match)
    return picked


def _maybe_fetch_auto_subtitles(
    exe: str, options: WebSourceOptions, url: str, info: dict[str, object]
) -> bool:
    auto_langs = _pick_auto_sub_langs(info, options.sub_langs)
    if not auto_langs:
        return False
    try:
        _run_ytdlp(_build_command(exe, options, url, auto_langs=auto_langs))
    except ExternalToolError as exc:
        logger.warning("yt-dlp auto-caption fallback skipped after error: %s", exc)
    return True


def _run_ytdlp(cmd: list[str]) -> dict[str, object]:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=YTDLP_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ExternalToolError(f"yt-dlp failed to execute: {exc}") from exc
    if proc.returncode != 0:
        raise ExternalToolError(f"yt-dlp failed (exit {proc.returncode}): {proc.stderr.strip()}")
    try:
        payload: object = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        raise ExternalToolError(f"yt-dlp returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExternalToolError("yt-dlp JSON payload is not an object.")
    return {str(key): value for key, value in payload.items()}


def chapters_from_dicts(raw: object, keys: tuple[str, str], duration_ms: int) -> list[RawChapter]:
    """Parse [{<start_key>, <end_key>, title, toc}] chapter dicts (yt-dlp / Podcasting 2.0)."""
    if not isinstance(raw, list):
        return []
    start_key, end_key = keys
    items: list[tuple[str, int, int | None]] = []
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("toc") is False:
            continue
        start_ms = seconds_to_ms(entry.get(start_key))
        if start_ms is None:
            continue
        title = entry.get("title")
        label = title if isinstance(title, str) else ""
        items.append((label, start_ms, seconds_to_ms(entry.get(end_key))))
    return build_raw_chapters(items, duration_ms)


def _lang_code(path: Path, video_id: str) -> str:
    return path.name[len(video_id) + 1 : -len(path.suffix)].lower()


def _select_subtitles(work_dir: Path, video_id: str, langs: tuple[str, ...]) -> list[Path]:
    candidates = [
        item
        for item in sorted(work_dir.iterdir())
        if item.is_file()
        and item.name.startswith(f"{video_id}.")
        and item.suffix.lower() in SUBTITLE_EXTS
    ]
    selected: list[Path] = []
    for raw_lang in langs:
        lang = raw_lang.lower()
        exact = [p for p in candidates if _lang_code(p, video_id) == lang]
        prefixed = [
            p
            for p in candidates
            if _lang_code(p, video_id).startswith(tuple(f"{lang}{sep}" for sep in LANG_SEPARATORS))
        ]
        pool = [p for p in (exact or prefixed) if p not in selected]
        if pool:
            selected.append(pool[0])
    for path in selected:
        if path.stat().st_size > MAX_SUBTITLE_BYTES:
            raise ExternalToolError(
                f"Subtitle file exceeds {MAX_SUBTITLE_BYTES} byte cap: {path.name}"
            )
    return [p.resolve() for p in selected]


def _find_media(work_dir: Path, video_id: str) -> Path:
    for item in sorted(work_dir.iterdir()):
        if item.is_file() and item.stem == video_id and item.suffix.lower() in MEDIA_EXTS:
            return item.resolve()
    raise ExternalToolError(f"yt-dlp reported success but no media file for '{video_id}' exists.")


def _safe_video_id(video_id: str) -> str:
    vid = video_id.strip()
    if (not vid) or ("/" in vid) or ("\\" in vid) or ("\x00" in vid) or vid in {".", ".."}:
        raise ExternalToolError(f"yt-dlp returned an unsafe video id: {vid!r}")
    return vid


def optional_http_url(value: object) -> str | None:
    """Return a validated public http(s) URL, or None for non-strings / forbidden URLs.

    Validation resolves DNS for hostnames, so metadata URLs such as thumbnails
    cost one lookup; that is acceptable here and keeps private targets out of
    the rendered document.
    """
    if not isinstance(value, str):
        return None
    try:
        return validate_http_url(value)
    except InputError:
        logger.warning("Ignoring non-http(s) or private metadata URL: %r", value)
        return None


def load_web_source(options: WebSourceOptions) -> MediaBundle:
    """Stage 1 adapter: web video URL -> MediaBundle via yt-dlp (metadata or offline archive)."""
    url = validate_http_url(options.url)
    options.work_dir.mkdir(parents=True, exist_ok=True)
    exe = _resolve_ytdlp(options.ytdlp_bin)
    info = _run_ytdlp(_build_command(exe, options, url))
    raw_id = info.get("id")
    if not isinstance(raw_id, str):
        raise ExternalToolError("yt-dlp JSON payload is missing a string 'id'.")
    video_id = _safe_video_id(raw_id)
    duration_ms = seconds_to_ms(info.get("duration")) or 0
    media_path: Path | None = None
    fingerprint = MediaFingerprint()
    if options.download:
        media_path = _find_media(options.work_dir, video_id)
        fingerprint = compute_file_fingerprint(media_path)
    raw_title = info.get("title")
    user_title = (options.title or "").strip()
    subtitles = _select_subtitles(options.work_dir, video_id, options.sub_langs)
    if not subtitles and _maybe_fetch_auto_subtitles(exe, options, url, info):
        subtitles = _select_subtitles(options.work_dir, video_id, options.sub_langs)
    logger.info("web source id=%s subs=%d download=%s", video_id, len(subtitles), options.download)
    return MediaBundle(
        source_kind=SourceKind.LOCAL_VIDEO if media_path is not None else SourceKind.WEB_VIDEO,
        title=user_title or (raw_title.strip() if isinstance(raw_title, str) else "") or video_id,
        duration_ms=duration_ms,
        media_path=str(media_path) if media_path is not None else None,
        source_url=url,
        subtitle_paths=[str(p) for p in subtitles],
        embedded_chapters=chapters_from_dicts(info.get("chapters"), WEB_CHAPTER_KEYS, duration_ms),
        fingerprint=fingerprint,
        thumbnail_url=optional_http_url(info.get("thumbnail")),
    )
