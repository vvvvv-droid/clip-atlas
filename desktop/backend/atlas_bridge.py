"""Bridge between ClipAtlas Studio live sessions / UI inputs and core ``clip_atlas.pipeline``,
plus multi-format bilingual export (.srt, .vtt, .md study notes with starred highlights),
sibling subtitle auto-detection, and persistent recent atlases history.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from clip_atlas.analyze import analyze_media
from clip_atlas.fs_safety import (
    reject_unsupported_uri_scheme,
    validate_safe_output_path,
    validate_safe_work_dir,
)
from clip_atlas.ingest import ingest_bundle
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import render_html
from clip_atlas.schema import SUBTITLE_EXTS
from clip_atlas.sources import load_local_source

from backend import default_data_dir, default_output_dir, resolve_binary
from backend.live_pipeline import LiveSegment

logger = logging.getLogger(__name__)

VALID_EXPORT_FILE_FORMATS = ("srt", "vtt", "md")
_MEDIA_EXTS = {
    ".mp4",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
    ".m4v",
    ".ts",
    ".mp3",
    ".m4a",
    ".wav",
    ".flac",
    ".ogg",
    ".aac",
    ".opus",
}
_SAFE_STEM_RE = re.compile(r"[^\w\u4e00-\u9fff\-]+")


class PreviewRegistry:
    """Bounded token registry mapping opaque tokens to generated HTML and optional local media."""

    def __init__(self, max_entries: int = 64) -> None:
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[Path, Path | None]] = OrderedDict()

    def register(self, html_path: Path, media_path: Path | None = None) -> str:
        token = secrets.token_urlsafe(12)
        resolved_html = html_path.resolve()
        resolved_media = media_path.resolve() if media_path and media_path.is_file() else None
        with self._lock:
            self._entries[token] = (resolved_html, resolved_media)
            self._entries.move_to_end(token)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return token

    def get_html(self, token: str) -> Path | None:
        with self._lock:
            entry = self._entries.get(token)
            if entry is None:
                return None
            html_path = entry[0]
            return html_path if html_path.is_file() else None

    def find_token_for_html(self, html_path: Path) -> str | None:
        resolved = html_path.resolve()
        with self._lock:
            for tok, (stored_html, _stored_media) in reversed(self._entries.items()):
                if stored_html == resolved and stored_html.is_file():
                    return tok
        return None

    def get_media(self, token: str) -> Path | None:
        with self._lock:
            entry = self._entries.get(token)
            if entry is None or entry[1] is None:
                return None
            media_path = entry[1]
            return media_path if media_path.is_file() else None


class RecentAtlasStore:
    """Persistent bounded list of recently generated interactive ClipAtlas HTML books."""

    def __init__(self, data_dir: Path | None = None, *, max_items: int = 12) -> None:
        self.data_dir = default_data_dir(data_dir)
        self.path = self.data_dir / "recent_atlases.json"
        self._max_items = max(4, int(max_items))
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = self._load()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)][: self._max_items]
        except Exception:
            pass
        return []

    def _save_locked(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._items, ensure_ascii=False, indent=2),
                encoding="utf-8",
                newline="\n",
            )
            os.replace(tmp, self.path)
        except Exception as exc:
            logger.debug("Could not persist recent_atlases.json: %s", exc)

    def record(self, item: dict[str, Any]) -> None:
        entry = {
            "title": str(item.get("title") or ""),
            "html_path": str(item.get("html_path") or ""),
            "preview_url": str(item.get("preview_url") or ""),
            "media_url": item.get("media_url"),
            "cues": int(item.get("cues") or 0),
            "chapters": int(item.get("chapters") or 0),
            "is_bilingual": bool(item.get("is_bilingual", False)),
            "size_bytes": int(item.get("size_bytes") or 0),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._items = [it for it in self._items if it.get("html_path") != entry["html_path"]]
            self._items.insert(0, entry)
            self._items = self._items[: self._max_items]
            self._save_locked()

    def list_items(self, registry: PreviewRegistry) -> list[dict[str, Any]]:
        """Return existing recent atlases, refreshing preview tokens once if server restarted."""
        result: list[dict[str, Any]] = []
        with self._lock:
            for idx, item in enumerate(self._items):
                html_str = str(item.get("html_path") or "")
                html_path = Path(html_str)
                if not html_str or not html_path.is_file():
                    continue
                preview_url = str(item.get("preview_url") or "")
                media_url = item.get("media_url")
                tok = preview_url.removeprefix("/api/atlas/preview/").strip("/")
                if not tok or registry.get_html(tok) is None:
                    existing_tok = registry.find_token_for_html(html_path)
                    if existing_tok is not None:
                        new_tok = existing_tok
                        has_media = registry.get_media(existing_tok) is not None
                    else:
                        archived_media = _find_archived_media(html_path)
                        new_tok = registry.register(html_path, archived_media)
                        has_media = archived_media is not None
                    preview_url = f"/api/atlas/preview/{new_tok}"
                    media_url = f"/api/atlas/media/{new_tok}" if has_media else None
                    updated_item = {**item, "preview_url": preview_url, "media_url": media_url}
                    self._items[idx] = updated_item
                    result.append(dict(updated_item))
                else:
                    result.append({**item, "preview_url": preview_url, "media_url": media_url})
        return result


def _format_vtt_ts(ms: int) -> str:
    clamped = max(0, int(ms))
    hours = clamped // 3_600_000
    rem = clamped % 3_600_000
    minutes = rem // 60_000
    rem %= 60_000
    seconds = rem // 1000
    millis = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _format_srt_ts(ms: int) -> str:
    return _format_vtt_ts(ms).replace(".", ",")


def _format_short_ts(ms: int) -> str:
    total_sec = max(0, int(ms) // 1000)
    hours = total_sec // 3600
    mins = (total_sec % 3600) // 60
    secs = total_sec % 60
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _sanitize_cue_line(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split()).strip()


def write_bilingual_vtt(segments: list[LiveSegment], vtt_path: Path) -> Path:
    """Write recorded live segments to a clean bilingual WebVTT file for ``clip-atlas``."""
    vtt_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = ["WEBVTT", ""]
    prev_start = 0

    for seg in segments:
        en = _sanitize_cue_line(seg.en)
        zh = _sanitize_cue_line(seg.zh)
        if not en and not zh:
            continue
        start_ms = max(prev_start, int(seg.start_ms))
        end_ms = max(start_ms + 250, int(seg.end_ms))
        prev_start = start_ms

        lines.append(f"{_format_vtt_ts(start_ms)} --> {_format_vtt_ts(end_ms)}")
        if zh and en:
            lines.append(zh)
            lines.append(en)
        elif zh:
            lines.append(zh)
        else:
            lines.append(en)
        lines.append("")

    vtt_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return vtt_path


def write_bilingual_srt(segments: list[LiveSegment], srt_path: Path) -> Path:
    """Write recorded live segments to standard SubRip (.srt) bilingual subtitle file."""
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    prev_start = 0
    cue_num = 1

    for seg in segments:
        en = _sanitize_cue_line(seg.en)
        zh = _sanitize_cue_line(seg.zh)
        if not en and not zh:
            continue
        start_ms = max(prev_start, int(seg.start_ms))
        end_ms = max(start_ms + 250, int(seg.end_ms))
        prev_start = start_ms

        lines = [str(cue_num), f"{_format_srt_ts(start_ms)} --> {_format_srt_ts(end_ms)}"]
        if zh and en:
            lines.append(zh)
            lines.append(en)
        elif zh:
            lines.append(zh)
        else:
            lines.append(en)
        blocks.append("\n".join(lines))
        cue_num += 1

    srt_path.write_text(
        "\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8", newline="\n"
    )
    return srt_path


def write_bilingual_markdown(
    segments: list[LiveSegment],
    md_path: Path,
    *,
    title: str,
    starred_only: bool = False,
) -> Path:
    """Write clean bilingual Markdown study notes with dedicated Starred Highlights section."""
    md_path.parent.mkdir(parents=True, exist_ok=True)
    usable = [s for s in segments if (_sanitize_cue_line(s.en) or _sanitize_cue_line(s.zh))]
    starred = [s for s in usable if s.starred]
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    lines: list[str] = [
        f"# {title}",
        "",
        f"- 导出时间：{stamp}",
        f"- 总字幕数：{len(usable)} 句",
        f"- 标星重点：{len(starred)} 句",
        "",
    ]

    if starred:
        lines.append("## ⭐ 重点标星 (Starred Highlights)")
        lines.append("")
        for seg in starred:
            ts = _format_short_ts(seg.start_ms)
            zh = _sanitize_cue_line(seg.zh)
            en = _sanitize_cue_line(seg.en)
            if zh and en:
                lines.append(f"- **`[{ts}]`** {zh}")
                lines.append(f"  > {en}")
            else:
                lines.append(f"- **`[{ts}]`** {zh or en}")
        lines.append("")

    if not starred_only:
        lines.append("## 完整双语笔记 (Full Transcript)")
        lines.append("")
        for seg in usable:
            ts = _format_short_ts(seg.start_ms)
            zh = _sanitize_cue_line(seg.zh)
            en = _sanitize_cue_line(seg.en)
            badge = " ⭐" if seg.starred else ""
            lines.append(f"### [{ts}]{badge}")
            if zh:
                lines.append(f"**{zh}**")
            if en:
                lines.append(f"> {en}")
            lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return md_path


def _slugify_stem(raw: str, fallback: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("_", raw.strip()).strip("_")
    return cleaned[:64] if cleaned else fallback


def _resolve_output_file(
    *,
    output_path: str | None,
    output_dir: str | None,
    default_dir: Path,
    stem_hint: str,
    ext: str,
) -> Path:
    suffix = ext if ext.startswith(".") else f".{ext}"
    if output_path and output_path.strip():
        target = Path(output_path.strip())
        if target.suffix.lower() != suffix.lower():
            target = target.with_suffix(suffix)
        validate_safe_output_path(target, label="Output path")
        target.parent.mkdir(parents=True, exist_ok=True)
        return target.resolve()

    out_dir = Path(output_dir.strip()) if output_dir and output_dir.strip() else default_dir
    validate_safe_work_dir(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = _slugify_stem(stem_hint, "clip_atlas")
    candidate = out_dir / f"{stem}_{stamp}{suffix}"
    validate_safe_output_path(candidate, label="Output path")
    return candidate.resolve()


def _find_archived_media(html_path: Path) -> Path | None:
    archive_dir = html_path.parent / f"{html_path.stem}_media"
    if not archive_dir.is_dir():
        return None
    for item in sorted(archive_dir.iterdir()):
        if item.is_file() and item.suffix.lower() in _MEDIA_EXTS:
            return item
    return None


def _auto_detect_sibling_subtitles(media_path: Path) -> list[Path]:
    """Locate sibling subtitle files matching ``media_path.stem`` (casefolded, exact + variants)."""
    if not media_path.is_file():
        return []
    parent = media_path.parent
    stem = media_path.stem
    stem_cf = stem.casefold()
    exact: list[Path] = []
    variants: list[Path] = []
    try:
        for ext in SUBTITLE_EXTS:
            cand = parent / f"{stem}{ext}"
            if cand.is_file():
                exact.append(cand.resolve())
        for item in sorted(parent.iterdir()):
            if not item.is_file() or item.suffix.lower() not in SUBTITLE_EXTS:
                continue
            item_cf = item.stem.casefold()
            if item_cf == stem_cf or any(
                item_cf.startswith(f"{stem_cf}{s}") for s in (".", "_", "-")
            ):
                variants.append(item.resolve())
    except OSError:
        pass
    return list(dict.fromkeys([*exact, *variants]))


def _assert_no_secret_leak(
    file_path: Path, secret: str, *, cleanup_paths: tuple[Path, ...] = ()
) -> None:
    key = secret.strip()
    if len(key) < 6 or not file_path.is_file():
        return
    content = file_path.read_text(encoding="utf-8", errors="ignore")
    if key in content:
        file_path.unlink(missing_ok=True)
        for extra in cleanup_paths:
            extra.unlink(missing_ok=True)
        raise RuntimeError("安全校验失败：检测到敏感 API Key，已中止导出。")


def export_live_session_to_file(
    *,
    segments: list[LiveSegment],
    fmt: str = "srt",
    title: str | None = None,
    output_path: str | None = None,
    output_dir: str | None = None,
    starred_only: bool = False,
    default_out_dir: Path | None = None,
    secret_to_guard: str = "",
) -> dict[str, Any]:
    """Export live bilingual cues to `.srt`, `.vtt`, or `.md` study notes."""
    normalized_fmt = (fmt or "srt").strip().lower().lstrip(".")
    if normalized_fmt == "markdown":
        normalized_fmt = "md"
    if normalized_fmt not in VALID_EXPORT_FILE_FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}（支持 srt / vtt / md / markdown）")

    usable = [s for s in segments if (_sanitize_cue_line(s.en) or _sanitize_cue_line(s.zh))]
    if starred_only:
        filtered = [s for s in usable if s.starred]
        if not filtered:
            raise ValueError("当前没有标星重点字幕，无法仅导出星标内容。")
        target_segments = filtered
    else:
        target_segments = usable

    if not target_segments:
        raise ValueError("当前还没有可导出的实时字幕记录，请先开始翻译产生字幕。")

    resolved_default = default_out_dir or default_output_dir()
    stamp_label = datetime.now().strftime("%Y-%m-%d %H:%M")
    final_title = (title or "").strip() or f"实时双语笔记 {stamp_label}"
    out_file = _resolve_output_file(
        output_path=output_path,
        output_dir=output_dir,
        default_dir=resolved_default,
        stem_hint=final_title,
        ext=f".{normalized_fmt}",
    )

    if normalized_fmt == "srt":
        write_bilingual_srt(target_segments, out_file)
    elif normalized_fmt == "vtt":
        write_bilingual_vtt(target_segments, out_file)
    else:
        write_bilingual_markdown(
            usable, out_file, title=final_title, starred_only=bool(starred_only)
        )

    _assert_no_secret_leak(out_file, secret_to_guard)
    content_preview = out_file.read_text(encoding="utf-8", errors="replace")[:400]
    starred_count = sum(1 for s in target_segments if s.starred)
    return {
        "ok": True,
        "format": normalized_fmt,
        "path": str(out_file),
        "file_path": str(out_file),
        "filename": out_file.name,
        "cues": len(target_segments),
        "starred_count": starred_count,
        "size_bytes": out_file.stat().st_size,
        "content_preview": content_preview,
    }


def export_live_session_to_atlas(
    *,
    segments: list[LiveSegment],
    title: str | None = None,
    output_path: str | None = None,
    output_dir: str | None = None,
    media_path: Path | None = None,
    default_out_dir: Path | None = None,
    registry: PreviewRegistry,
    recent_store: RecentAtlasStore | None = None,
    secret_to_guard: str = "",
) -> dict[str, Any]:
    """Export live bilingual segments to `.vtt` and build a single-file `clip-atlas` HTML book,
    preserving starred highlights (``is_highlight=True``) and clean chapter grouping.
    """
    usable = [s for s in segments if (s.en.strip() or s.zh.strip())]
    if not usable:
        raise ValueError("当前还没有可导出的实时字幕记录，请先开始翻译产生字幕。")

    resolved_default = default_out_dir or default_output_dir()
    stamp_label = datetime.now().strftime("%Y-%m-%d %H:%M")
    final_title = (title or "").strip() or (
        f"{media_path.stem} 双语实时笔记"
        if media_path is not None
        else f"实时翻译笔记 {stamp_label}"
    )

    html_path = _resolve_output_file(
        output_path=output_path,
        output_dir=output_dir,
        default_dir=resolved_default,
        stem_hint=final_title,
        ext=".html",
    )
    vtt_path = html_path.with_suffix(".vtt")
    validate_safe_output_path(vtt_path, label="Subtitle output path")
    write_bilingual_vtt(usable, vtt_path)
    _assert_no_secret_leak(vtt_path, secret_to_guard)

    valid_media = media_path if media_path is not None and media_path.is_file() else None
    starred_segs = [s for s in usable if s.starred]

    if starred_segs:
        ffmpeg_bin = resolve_binary("ffmpeg") or "ffmpeg"
        ffprobe_bin = resolve_binary("ffprobe") or "ffprobe"
        bundle = load_local_source(
            media_path=valid_media,
            subtitle_paths=[vtt_path],
            title=final_title,
        )
        parsed = ingest_bundle(bundle, ffprobe_bin=ffprobe_bin)
        doc = analyze_media(parsed, ffmpeg_bin=ffmpeg_bin)

        starred_texts = {
            _sanitize_cue_line(s.zh or s.en) for s in starred_segs if (s.zh or s.en).strip()
        }
        starred_starts = [int(s.start_ms) for s in starred_segs]
        updated_cues = []
        for cue in doc.cues:
            is_match = cue.text_primary in starred_texts or any(
                abs(cue.start_ms - st) <= 300 for st in starred_starts
            )
            updated_cues.append(cue.model_copy(update={"is_highlight": True}) if is_match else cue)
        doc = doc.model_copy(update={"cues": updated_cues})
        render_html(doc, output_path=html_path)
    else:
        opts = BuildOptions(
            media_path=valid_media,
            subtitle_paths=[vtt_path],
            output_path=html_path,
            title=final_title,
            ffmpeg_bin=resolve_binary("ffmpeg") or "ffmpeg",
            ffprobe_bin=resolve_binary("ffprobe") or "ffprobe",
            ytdlp_bin=resolve_binary("yt-dlp") or "yt-dlp",
        )
        doc = run_build_pipeline(opts)

    _assert_no_secret_leak(html_path, secret_to_guard, cleanup_paths=(vtt_path,))

    token = registry.register(html_path, valid_media)
    result = {
        "ok": True,
        "title": doc.title,
        "html_path": str(html_path),
        "vtt_path": str(vtt_path),
        "preview_url": f"/api/atlas/preview/{token}",
        "media_url": f"/api/atlas/media/{token}" if valid_media is not None else None,
        "doc_id": doc.doc_id,
        "cues": len(doc.cues),
        "chapters": len(doc.chapters),
        "starred_count": len(starred_segs),
        "is_bilingual": doc.is_bilingual,
        "size_bytes": html_path.stat().st_size,
    }
    if recent_store is not None:
        recent_store.record(result)
    return result


def build_atlas_from_input(
    *,
    input_target: str,
    subtitle_paths: list[str] | None = None,
    title: str | None = None,
    download: bool = False,
    rss: bool = False,
    episode: int = 0,
    output_dir: str | None = None,
    output_path: str | None = None,
    default_out_dir: Path | None = None,
    registry: PreviewRegistry,
    recent_store: RecentAtlasStore | None = None,
    secret_to_guard: str = "",
) -> dict[str, Any]:
    """Build a single-file interactive HTML atlas from a local file, subtitle, web URL, or RSS feed."""
    target = (input_target or "").strip()
    if not target:
        raise ValueError("请输入本地视频/字幕路径，或粘贴 YouTube / B站 / 播客 RSS 链接。")
    reject_unsupported_uri_scheme(target)

    sub_list = [Path(p.strip()) for p in (subtitle_paths or []) if p and p.strip()]
    resolved_default = default_out_dir or default_output_dir()
    is_url = target.lower().startswith(("http://", "https://"))

    media_path: Path | None = None
    source_url: str | None = None
    rss_url: str | None = None
    all_subs: list[Path] | None = sub_list or None

    if rss or is_url:
        if rss:
            rss_url = target
        else:
            source_url = target
        stem_hint = (title or "").strip() or "web_atlas"
    else:
        local_path = Path(target)
        if local_path.suffix.lower() in SUBTITLE_EXTS:
            all_subs = [local_path, *(sub_list or [])]
            stem_hint = (title or "").strip() or local_path.stem
        else:
            media_path = local_path
            stem_hint = (title or "").strip() or local_path.stem
            if not all_subs:
                detected = _auto_detect_sibling_subtitles(local_path)
                if detected:
                    all_subs = detected

    html_path = _resolve_output_file(
        output_path=output_path,
        output_dir=output_dir,
        default_dir=resolved_default,
        stem_hint=stem_hint,
        ext=".html",
    )

    opts = BuildOptions(
        media_path=media_path,
        subtitle_paths=all_subs,
        output_path=html_path,
        title=(title or "").strip() or None,
        ffmpeg_bin=resolve_binary("ffmpeg") or "ffmpeg",
        ffprobe_bin=resolve_binary("ffprobe") or "ffprobe",
        source_url=source_url,
        rss_url=rss_url,
        download=bool(download),
        episode_index=max(0, int(episode)),
        ytdlp_bin=resolve_binary("yt-dlp") or "yt-dlp",
    )
    doc = run_build_pipeline(opts)
    _assert_no_secret_leak(html_path, secret_to_guard)

    serve_media = (
        media_path if media_path and media_path.is_file() else _find_archived_media(html_path)
    )
    token = registry.register(html_path, serve_media)
    result = {
        "ok": True,
        "title": doc.title,
        "html_path": str(html_path),
        "preview_url": f"/api/atlas/preview/{token}",
        "media_url": f"/api/atlas/media/{token}" if serve_media is not None else None,
        "doc_id": doc.doc_id,
        "cues": len(doc.cues),
        "chapters": len(doc.chapters),
        "is_bilingual": doc.is_bilingual,
        "size_bytes": html_path.stat().st_size,
    }
    if recent_store is not None:
        recent_store.record(result)
    return result


__all__ = [
    "VALID_EXPORT_FILE_FORMATS",
    "PreviewRegistry",
    "RecentAtlasStore",
    "build_atlas_from_input",
    "export_live_session_to_atlas",
    "export_live_session_to_file",
    "write_bilingual_markdown",
    "write_bilingual_srt",
    "write_bilingual_vtt",
]
