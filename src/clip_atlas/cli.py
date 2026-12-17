from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from clip_atlas import __version__
from clip_atlas.analyze import detect_ffmpeg_fps_mode
from clip_atlas.errors import AuditError, ClipAtlasError, InputError
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import MAX_HTML_BYTES, audit_html
from clip_atlas.schema import SUBTITLE_EXTS as SUBTITLE_EXTS

app = typer.Typer(name="clip-atlas", help="Offline-first interactive video/podcast index builder.")


def _find_tool_exe(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).resolve().parent))


def _probe_tool(name: str, version_flag: str = "--version") -> str:
    exe = _find_tool_exe(name)
    if not exe:
        return "MISSING"
    try:
        proc = subprocess.run(
            [exe, version_flag],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "ERROR"
    first = (proc.stdout or proc.stderr or "").splitlines()
    return first[0].strip() if first else exe


def _route_input(target: str, subtitle: list[Path] | None, *, rss: bool) -> BuildOptions:
    if rss or target.lower().startswith(("http://", "https://")):
        return BuildOptions(
            subtitle_paths=subtitle,
            rss_url=target if rss else None,
            source_url=None if rss else target,
        )
    local = Path(target)
    if local.suffix.lower() in SUBTITLE_EXTS:
        return BuildOptions(subtitle_paths=[local, *(subtitle or [])])
    return BuildOptions(media_path=local, subtitle_paths=subtitle)


@app.command()
def build(
    input_target: Annotated[str, typer.Argument(help="Local media/subtitle path or http(s) URL")],
    subtitle: Annotated[list[Path] | None, typer.Option("-s", "--subtitle")] = None,
    output: Annotated[Path, typer.Option("-o", "--output")] = Path("index.html"),
    work_dir: Annotated[Path | None, typer.Option("--work-dir")] = None,
    title: Annotated[str | None, typer.Option("--title")] = None,
    *,
    _rss: Annotated[bool, typer.Option("--rss", help="Treat URL as Podcasting 2.0 RSS")] = False,
    _download: Annotated[bool, typer.Option("--download", help="Archive web media")] = False,
    _episode: Annotated[int, typer.Option("--episode", min=0, help="RSS episode index")] = 0,
) -> None:
    """Build an audited single-file interactive HTML book from local media/subtitles or a URL."""
    base = _route_input(input_target.strip(), subtitle, rss=_rss)
    opts = replace(base, output_path=output, work_dir=work_dir, title=title)
    opts = replace(opts, download=_download, episode_index=_episode)
    try:
        doc = run_build_pipeline(opts)
    except ClipAtlasError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise typer.Exit(code=exc.exit_code) from exc
    print(f"[OK] Built {output} (doc_id={doc.doc_id}, chapters={len(doc.chapters)})")


@app.command()
def audit(html_path: Annotated[Path, typer.Argument(help="Generated HTML file to audit")]) -> None:
    """Run clip-atlas quality gates on an existing single-file HTML."""
    try:
        if not html_path.is_file():
            raise InputError(f"HTML file not found: {html_path}")
        file_size = html_path.stat().st_size
        if file_size > MAX_HTML_BYTES:
            raise AuditError(
                f"HTML file exceeds 2.5 MB limit ({file_size} > {MAX_HTML_BYTES} bytes)."
            )
        try:
            html_text = html_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise AuditError(f"HTML file is not valid UTF-8: {exc}") from exc
        doc = audit_html(html_text)
    except ClipAtlasError as exc:
        print(f"[AUDIT FAILED] {exc}", file=sys.stderr)
        raise typer.Exit(code=exc.exit_code) from exc
    print(f"[AUDIT PASS] {html_path.name} (doc_id={doc.doc_id}, cues={len(doc.cues)})")


@app.command()
def doctor() -> None:
    """Check Python, ffmpeg (-fps_mode), ffprobe, node, and yt-dlp availability."""
    print(f"clip-atlas: {__version__}")
    print(f"python:     {sys.version.split()[0]}")
    print(f"ffmpeg:     {_probe_tool('ffmpeg', '-version')}")
    try:
        fps_mode = " ".join(detect_ffmpeg_fps_mode("ffmpeg"))
    except ClipAtlasError:
        fps_mode = "unavailable"
    print(f"fps_mode:   {fps_mode}")
    print(f"ffprobe:    {_probe_tool('ffprobe', '-version')}")
    print(f"node:       {_probe_tool('node', '--version')}")
    print(f"yt-dlp:     {_probe_tool('yt-dlp', '--version')}")
