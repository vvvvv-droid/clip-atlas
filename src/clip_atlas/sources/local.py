from __future__ import annotations

import logging
from pathlib import Path

from clip_atlas.errors import InputError
from clip_atlas.schema import SUBTITLE_EXTS as SUBTITLE_EXTS
from clip_atlas.schema import MediaBundle, MediaFingerprint, SourceKind

logger = logging.getLogger(__name__)

FULL_HASH_LIMIT = 524_288
EDGE_CHUNK_BYTES = 262_144
FNV_OFFSET_BASIS = 0xCBF29CE484222325
FNV_PRIME = 0x100000001B3
FNV_MASK = 0xFFFFFFFFFFFFFFFF

AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".opus", ".wma"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts"}
STEM_SEPARATORS = (".", "_", "-")


def _fnv1a_update(h: int, data: bytes) -> int:
    for byte in data:
        h = ((h ^ byte) * FNV_PRIME) & FNV_MASK
    return h


def compute_bytes_fnv1a(data: bytes, file_size: int | None = None) -> str:
    """Compute frozen 64-bit FNV-1a hex fingerprint over sampled bytes + ':size'."""
    actual_size = len(data) if file_size is None else file_size
    if actual_size < 0:
        raise InputError(f"Negative file size is invalid: {actual_size}")
    if len(data) <= FULL_HASH_LIMIT:
        sampled = data
    else:
        sampled = data[:EDGE_CHUNK_BYTES] + data[-EDGE_CHUNK_BYTES:]
    h = _fnv1a_update(FNV_OFFSET_BASIS, sampled)
    h = _fnv1a_update(h, f":{actual_size}".encode("ascii"))
    return f"{h:016x}"


def compute_file_fingerprint(media_path: Path) -> MediaFingerprint:
    """Read head+tail slices from disk and return frozen 64-bit FNV-1a MediaFingerprint."""
    if not media_path.is_file():
        raise InputError(f"Media file not found: {media_path}")
    file_size = media_path.stat().st_size
    with media_path.open("rb") as fh:
        if file_size <= FULL_HASH_LIMIT:
            sampled = fh.read()
        else:
            head = fh.read(EDGE_CHUNK_BYTES)
            fh.seek(file_size - EDGE_CHUNK_BYTES)
            tail = fh.read(EDGE_CHUNK_BYTES)
            sampled = head + tail
    hex_digest = compute_bytes_fnv1a(sampled, file_size=file_size)
    return MediaFingerprint(file_size=file_size, edge_fnv1a_hex=hex_digest)


def _matches_media_stem(sub_stem: str, media_stem: str) -> bool:
    sub_cf = sub_stem.casefold()
    media_cf = media_stem.casefold()
    if sub_cf == media_cf:
        return True
    return any(sub_cf.startswith(f"{media_cf}{sep}") for sep in STEM_SEPARATORS)


def _discover_sibling_subtitles(media_path: Path) -> list[Path]:
    exact: list[Path] = []
    variants: list[Path] = []
    stem = media_path.stem
    parent = media_path.parent
    for ext in SUBTITLE_EXTS:
        candidate = parent / f"{stem}{ext}"
        if candidate.is_file():
            exact.append(candidate.resolve())
    for item in sorted(parent.iterdir()):
        if (
            item.is_file()
            and item.suffix.lower() in SUBTITLE_EXTS
            and _matches_media_stem(item.stem, stem)
        ):
            variants.append(item.resolve())
    return list(dict.fromkeys([*exact, *variants]))


def _classify_source_kind(media_path: Path | None) -> SourceKind:
    if media_path is None:
        return SourceKind.LOCAL_AUDIO
    ext = media_path.suffix.lower()
    if ext in AUDIO_EXTS:
        return SourceKind.LOCAL_AUDIO
    if ext in VIDEO_EXTS:
        return SourceKind.LOCAL_VIDEO
    raise InputError(f"Unsupported local media extension '{ext}': {media_path.name}")


def _validate_subtitles(subtitle_paths: list[Path]) -> list[Path]:
    resolved: list[Path] = []
    for sub in subtitle_paths:
        if not sub.is_file():
            raise InputError(f"Subtitle file not found: {sub}")
        if sub.suffix.lower() not in SUBTITLE_EXTS:
            raise InputError(f"Unsupported subtitle extension '{sub.suffix}': {sub.name}")
        resolved.append(sub.resolve())
    return list(dict.fromkeys(resolved))


def load_local_source(
    media_path: Path | None = None,
    subtitle_paths: list[Path] | None = None,
    title: str | None = None,
) -> MediaBundle:
    """Stage 1 adapter: validate local media and/or subtitle paths into a MediaBundle."""
    if media_path is None and not subtitle_paths:
        raise InputError("At least one of media_path or subtitle_paths must be provided.")

    resolved_media: Path | None = None
    fingerprint = MediaFingerprint()
    if media_path is not None:
        if not media_path.is_file():
            raise InputError(f"Media file not found: {media_path}")
        resolved_media = media_path.resolve()
        fingerprint = compute_file_fingerprint(resolved_media)

    if resolved_media is not None:
        resolved_subs = (
            _validate_subtitles(subtitle_paths)
            if subtitle_paths
            else _discover_sibling_subtitles(resolved_media)
        )
        default_title = resolved_media.stem
    else:
        resolved_subs = _validate_subtitles(subtitle_paths or [])
        default_title = resolved_subs[0].stem

    source_kind = _classify_source_kind(resolved_media)
    logger.info(
        "Loaded local source kind=%s media=%s subs=%d",
        source_kind.value,
        resolved_media.name if resolved_media else "none",
        len(resolved_subs),
    )
    return MediaBundle(
        source_kind=source_kind,
        title=title.strip() if title and title.strip() else default_title,
        media_path=str(resolved_media) if resolved_media is not None else None,
        subtitle_paths=[str(p) for p in resolved_subs],
        fingerprint=fingerprint,
    )
