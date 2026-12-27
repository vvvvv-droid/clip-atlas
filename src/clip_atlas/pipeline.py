from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from clip_atlas.analyze import analyze_media
from clip_atlas.ingest import ingest_bundle
from clip_atlas.render import render_html
from clip_atlas.schema import AtlasDocument, MediaBundle
from clip_atlas.sources import (
    RssSourceOptions,
    WebSourceOptions,
    load_local_source,
    load_rss_source,
    load_web_source,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildOptions:
    media_path: Path | None = None
    subtitle_paths: list[Path] | None = None
    output_path: Path = Path("index.html")
    work_dir: Path | None = None
    title: str | None = None
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    source_url: str | None = None
    rss_url: str | None = None
    download: bool = False
    episode_index: int = 0
    ytdlp_bin: str = "yt-dlp"


def _load_remote_bundle(options: BuildOptions, staging_dir: Path) -> MediaBundle | None:
    if options.rss_url is not None:
        return load_rss_source(
            RssSourceOptions(
                feed_url=options.rss_url,
                work_dir=staging_dir,
                episode_index=options.episode_index,
                title=options.title,
            )
        )
    if options.source_url is not None:
        return load_web_source(
            WebSourceOptions(
                url=options.source_url,
                work_dir=staging_dir,
                download=options.download,
                title=options.title,
                ytdlp_bin=options.ytdlp_bin,
            )
        )
    return None


def _load_bundle(options: BuildOptions, staging_dir: Path) -> MediaBundle:
    remote = _load_remote_bundle(options, staging_dir)
    if remote is None:
        return load_local_source(
            media_path=options.media_path,
            subtitle_paths=options.subtitle_paths,
            title=options.title,
        )
    if not options.subtitle_paths:
        return remote
    user_subs = load_local_source(subtitle_paths=options.subtitle_paths).subtitle_paths
    return remote.model_copy(update={"subtitle_paths": user_subs})


def _persist(work_dir: Path | None, name: str, payload: str) -> None:
    if work_dir is not None:
        (work_dir / name).write_text(payload, encoding="utf-8", newline="\n")


def _run_stages(options: BuildOptions, staging_dir: Path) -> AtlasDocument:
    staging_dir.mkdir(parents=True, exist_ok=True)
    bundle = _load_bundle(options, staging_dir)
    _persist(options.work_dir, "source.json", bundle.model_dump_json(indent=2))
    parsed = ingest_bundle(bundle, ffprobe_bin=options.ffprobe_bin)
    _persist(options.work_dir, "parsed.json", parsed.model_dump_json(indent=2))
    doc = analyze_media(parsed, ffmpeg_bin=options.ffmpeg_bin)
    _persist(options.work_dir, "atlas.json", doc.model_dump_json(indent=2))
    render_html(doc, output_path=options.output_path)
    logger.info("Pipeline completed: %s", options.output_path)
    return doc


def _persistent_staging_dir(options: BuildOptions) -> Path | None:
    if options.work_dir is not None:
        return options.work_dir
    if options.download and options.source_url is not None and options.rss_url is None:
        return options.output_path.parent / f"{options.output_path.stem}_media"
    return None


def run_build_pipeline(options: BuildOptions) -> AtlasDocument:
    """Orchestrate Stage 1 -> 2 -> 3 -> 4 with optional stage JSON persistence.

    Remote subtitle/transcript downloads land in ``work_dir`` when given, in a sibling
    ``<output-stem>_media/`` archive dir for ``download=True``, else in a temp dir that
    lives for the whole pipeline run (so ingest can still read the files).
    """
    staging = _persistent_staging_dir(options)
    if staging is not None:
        return _run_stages(options, staging)
    with tempfile.TemporaryDirectory(prefix="clip-atlas-", ignore_cleanup_errors=True) as tmp:
        return _run_stages(options, Path(tmp))
