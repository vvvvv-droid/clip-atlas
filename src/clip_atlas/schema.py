from __future__ import annotations

import hashlib
from enum import StrEnum

from pydantic import BaseModel, Field, model_validator

MAX_HTML_BYTES = 2_500_000
MAX_DURATION_MS = 3_600_000_000  # 1,000 hours upper bound
MAX_SUBTITLE_BYTES = 10_485_760
SUBTITLE_EXTS: tuple[str, ...] = (".srt", ".vtt", ".ass", ".ssa")
HTML_JSON_ESCAPE_CHARS: tuple[str, ...] = ("&", "<", ">", "\u2028", "\u2029")
CJK_CHAR_RANGE = r"\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"


class SourceKind(StrEnum):
    LOCAL_VIDEO = "local_video"
    LOCAL_AUDIO = "local_audio"
    WEB_VIDEO = "web_video"
    PODCAST_RSS = "podcast_rss"


class MediaFingerprint(BaseModel):
    """Lightweight fingerprint for pure-JS local media matching under file://."""

    file_size: int = Field(default=0, ge=0)
    edge_fnv1a_hex: str = Field(default="", pattern=r"^([0-9a-f]{16})?$")


class RawChapter(BaseModel):
    """Raw container or web metadata chapter before analysis."""

    title: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def check_time_order(self) -> RawChapter:
        if self.end_ms < self.start_ms:
            raise ValueError(f"RawChapter end_ms ({self.end_ms}) < start_ms ({self.start_ms})")
        return self


class MediaBundle(BaseModel):
    """Stage 1: sources/ output contract (source.json)."""

    source_kind: SourceKind
    title: str
    duration_ms: int = Field(default=0, ge=0)
    fps: float | None = Field(default=None, gt=0)
    media_path: str | None = None
    source_url: str | None = None
    subtitle_paths: list[str] = Field(default_factory=list)
    embedded_chapters: list[RawChapter] = Field(default_factory=list)
    fingerprint: MediaFingerprint = Field(default_factory=MediaFingerprint)
    thumbnail_url: str | None = None


class Cue(BaseModel):
    """Single cleaned subtitle/transcript segment."""

    id: int = Field(ge=0)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    text_primary: str
    text_secondary: str | None = None
    chapter_id: int = Field(default=0, ge=0)
    is_highlight: bool = False

    @model_validator(mode="after")
    def check_time_order(self) -> Cue:
        if self.end_ms < self.start_ms:
            raise ValueError(f"Cue {self.id}: end_ms ({self.end_ms}) < start_ms ({self.start_ms})")
        return self


class ParsedMedia(BaseModel):
    """Stage 2: ingest/ output contract (parsed.json)."""

    bundle: MediaBundle
    is_bilingual: bool = False
    cues: list[Cue] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_monotonic_cues(self) -> ParsedMedia:
        seen_ids: set[int] = set()
        for prev, curr in zip(self.cues, self.cues[1:], strict=False):
            if curr.start_ms < prev.start_ms:
                raise ValueError(
                    f"Non-monotonic cues: cue {curr.id} ({curr.start_ms}ms) < "
                    f"cue {prev.id} ({prev.start_ms}ms)"
                )
        for cue in self.cues:
            if cue.id in seen_ids:
                raise ValueError(f"Duplicate cue id: {cue.id}")
            seen_ids.add(cue.id)
        return self


class Keyframe(BaseModel):
    """Deduplicated, compressed visual keyframe."""

    id: int = Field(ge=0)
    timestamp_ms: int = Field(ge=0)
    chapter_id: int = Field(ge=0)
    webp_base64: str = Field(pattern=r"^data:image/webp;base64,[A-Za-z0-9+/=]+$")
    phash: str = ""


class Chapter(BaseModel):
    """Semantically segmented chapter."""

    id: int = Field(ge=0)
    title: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    summary: str = ""
    keyframe_id: int | None = None
    cue_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_time_order(self) -> Chapter:
        if self.end_ms < self.start_ms:
            raise ValueError(
                f"Chapter {self.id}: end_ms ({self.end_ms}) < start_ms ({self.start_ms})"
            )
        return self


def _ensure_unique_ids(ids: list[int], label: str) -> set[int]:
    seen: set[int] = set()
    for item_id in ids:
        if item_id in seen:
            raise ValueError(f"Duplicate {label} id: {item_id}")
        seen.add(item_id)
    return seen


class AtlasDocument(BaseModel):
    """Stage 3: analyze/ output and sole render/ consumer contract (atlas.json)."""

    schema_version: str = "1.1"
    doc_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    title: str
    source_kind: SourceKind
    duration_ms: int = Field(ge=0)
    fps: float | None = Field(default=None, gt=0)
    media_filename: str | None = Field(default=None, pattern=r"^[^/\\]+$")
    source_url: str | None = None
    fingerprint: MediaFingerprint = Field(default_factory=MediaFingerprint)
    is_bilingual: bool = False
    chapters: list[Chapter] = Field(default_factory=list)
    cues: list[Cue] = Field(default_factory=list)
    keyframes: list[Keyframe] = Field(default_factory=list)

    def _validate_chapter_refs(
        self, keyframe_ids: set[int], cue_chapter_map: dict[int, int]
    ) -> None:
        claimed_cues: set[int] = set()
        for ch in self.chapters:
            if ch.keyframe_id is not None and ch.keyframe_id not in keyframe_ids:
                raise ValueError(f"Chapter {ch.id} references missing keyframe_id={ch.keyframe_id}")
            for cid in ch.cue_ids:
                if cid not in cue_chapter_map:
                    raise ValueError(f"Chapter {ch.id} references missing cue_id={cid}")
                if cid in claimed_cues:
                    raise ValueError(f"Duplicate cue_id={cid} across chapters")
                if cue_chapter_map[cid] != ch.id:
                    raise ValueError(
                        f"Chapter {ch.id} lists cue_id={cid} owned by chapter "
                        f"{cue_chapter_map[cid]}"
                    )
                claimed_cues.add(cid)

    def _validate_child_chapter_refs(self, chapter_ids: set[int]) -> None:
        if not chapter_ids:
            if self.cues or self.keyframes:
                raise ValueError("Cues or keyframes cannot exist when chapters list is empty")
            return
        for cue in self.cues:
            if cue.chapter_id not in chapter_ids:
                raise ValueError(f"Cue {cue.id} references missing chapter_id={cue.chapter_id}")
        for kf in self.keyframes:
            if kf.chapter_id not in chapter_ids:
                raise ValueError(f"Keyframe {kf.id} references missing chapter_id={kf.chapter_id}")

    def _validate_monotonic_order(self) -> None:
        for prev_ch, curr_ch in zip(self.chapters, self.chapters[1:], strict=False):
            if curr_ch.start_ms < prev_ch.start_ms:
                raise ValueError(
                    f"Non-monotonic chapters: {curr_ch.id} ({curr_ch.start_ms}ms) < "
                    f"{prev_ch.id} ({prev_ch.start_ms}ms)"
                )
        for prev_cue, curr_cue in zip(self.cues, self.cues[1:], strict=False):
            if curr_cue.start_ms < prev_cue.start_ms:
                raise ValueError(
                    f"Non-monotonic cues: {curr_cue.id} ({curr_cue.start_ms}ms) < "
                    f"{prev_cue.id} ({prev_cue.start_ms}ms)"
                )
        for prev_kf, curr_kf in zip(self.keyframes, self.keyframes[1:], strict=False):
            if curr_kf.timestamp_ms < prev_kf.timestamp_ms:
                raise ValueError(
                    f"Non-monotonic keyframes: {curr_kf.id} ({curr_kf.timestamp_ms}ms) < "
                    f"{prev_kf.id} ({prev_kf.timestamp_ms}ms)"
                )

    @model_validator(mode="after")
    def check_referential_integrity(self) -> AtlasDocument:
        chapter_ids = _ensure_unique_ids([ch.id for ch in self.chapters], "chapter")
        _ensure_unique_ids([cue.id for cue in self.cues], "cue")
        keyframe_ids = _ensure_unique_ids([kf.id for kf in self.keyframes], "keyframe")
        cue_chapter_map = {cue.id: cue.chapter_id for cue in self.cues}
        self._validate_chapter_refs(keyframe_ids, cue_chapter_map)
        self._validate_child_chapter_refs(chapter_ids)
        self._validate_monotonic_order()
        return self


def compute_doc_id(
    source_kind: SourceKind,
    duration_ms: int,
    fingerprint_hex: str,
    source_url: str | None,
    first_cues: list[str],
) -> str:
    """Deterministic doc_id preserving localStorage notes across subtitle re-cleaning.

    v3.0 stability rule:
    - When a local media fingerprint is available, anchor strictly on
      (source_kind, duration_ms, fingerprint_hex) so subtitle-cleaning tweaks
      never invalidate user notes.
    - Otherwise fall back to source_url + normalized first 3 cues.
    """
    if fingerprint_hex:
        payload = f"fp:{source_kind.value}:{duration_ms}:{fingerprint_hex}"
    else:
        sample = "|".join(" ".join(c.split())[:64] for c in first_cues[:3])
        payload = f"meta:{source_kind.value}:{duration_ms}:{source_url or ''}:{sample}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
