from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from clip_atlas.analyze import analyze_media
from clip_atlas.ingest import ingest_bundle
from clip_atlas.render import render_html
from clip_atlas.schema import AtlasDocument
from clip_atlas.sources import load_local_source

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


def run_build_pipeline(options: BuildOptions) -> AtlasDocument:
    """Orchestrate Stage 1 -> 2 -> 3 -> 4 with optional stage JSON persistence."""
    bundle = load_local_source(
        media_path=options.media_path,
        subtitle_paths=options.subtitle_paths,
        title=options.title,
    )
    if options.work_dir is not None:
        options.work_dir.mkdir(parents=True, exist_ok=True)
        (options.work_dir / "source.json").write_text(
            bundle.model_dump_json(indent=2), encoding="utf-8"
        )

    parsed = ingest_bundle(bundle, ffprobe_bin=options.ffprobe_bin)
    if options.work_dir is not None:
        (options.work_dir / "parsed.json").write_text(
            parsed.model_dump_json(indent=2), encoding="utf-8"
        )

    doc = analyze_media(parsed, ffmpeg_bin=options.ffmpeg_bin)
    if options.work_dir is not None:
        (options.work_dir / "atlas.json").write_text(
            doc.model_dump_json(indent=2), encoding="utf-8"
        )

    render_html(doc, output_path=options.output_path)
    logger.info("Pipeline completed: %s", options.output_path)
    return doc
