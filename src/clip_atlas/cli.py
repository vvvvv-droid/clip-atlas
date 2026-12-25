from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from clip_atlas import __version__, fs_safety
from clip_atlas.analyze import detect_ffmpeg_fps_mode
from clip_atlas.errors import ClipAtlasError, InputError
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import MAX_HTML_BYTES, audit_html
from clip_atlas.schema import SUBTITLE_EXTS as SUBTITLE_EXTS

app = typer.Typer(name="clip-atlas", help="Offline-first interactive video/podcast index builder.")


def _find_tool_exe(name: str) -> str | None:
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")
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
    if proc.returncode != 0:
        return f"ERROR (exit {proc.returncode})"
    first = (proc.stdout or proc.stderr or "").splitlines()
    return first[0].strip() if first else exe


def _route_input(target: str, subtitle: list[Path] | None, *, rss: bool) -> BuildOptions:
    fs_safety.reject_unsupported_uri_scheme(target)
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


def _exit_on_error(prefix: str, exc: ClipAtlasError | OSError) -> typer.Exit:
    code = exc.exit_code if isinstance(exc, ClipAtlasError) else InputError.exit_code
    print(f"[{prefix}] {exc}", file=sys.stderr)
    return typer.Exit(code=code)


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
    try:
        fs_safety.validate_safe_output_path(output)
        if work_dir is not None:
            fs_safety.validate_safe_work_dir(work_dir)
        base = _route_input(input_target.strip(), subtitle, rss=_rss)
        opts = replace(base, output_path=output, work_dir=work_dir, title=title)
        doc = run_build_pipeline(replace(opts, download=_download, episode_index=_episode))
    except (ClipAtlasError, OSError) as exc:
        raise _exit_on_error("ERROR", exc) from exc
    print(f"[OK] Built {output} (doc_id={doc.doc_id}, chapters={len(doc.chapters)})")


@app.command()
def audit(html_path: Annotated[Path, typer.Argument(help="Generated HTML file to audit")]) -> None:
    """Run clip-atlas quality gates on an existing single-file HTML."""
    try:
        doc = audit_html(fs_safety.read_audit_html_text(html_path, MAX_HTML_BYTES))
    except (ClipAtlasError, OSError) as exc:
        raise _exit_on_error("AUDIT FAILED", exc) from exc
    print(f"[AUDIT PASS] {html_path.name} (doc_id={doc.doc_id}, cues={len(doc.cues)})")


@app.command()
def doctor() -> None:
    """Check Python, ffmpeg (-fps_mode), ffprobe, node, and yt-dlp availability."""
    print(f"clip-atlas: {__version__}\npython:     {sys.version.split()[0]}")
    print(f"ffmpeg:     {_probe_tool('ffmpeg', '-version')}")
    try:
        fps_mode = " ".join(detect_ffmpeg_fps_mode("ffmpeg"))
    except ClipAtlasError:
        fps_mode = "unavailable"
    print(f"fps_mode:   {fps_mode}\nffprobe:    {_probe_tool('ffprobe', '-version')}")
    print(f"node:       {_probe_tool('node', '--version')}\nyt-dlp:     {_probe_tool('yt-dlp')}")
