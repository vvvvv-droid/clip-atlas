from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clip_atlas.cli import app
from clip_atlas.errors import AuditError
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.render import audit_html, escape_json_for_html

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HERMES_FFMPEG_DIR = (
    Path.home() / "AppData" / "Local" / "hermes" / "tools" / "ffmpeg-9.0.1-win32-x64" / "bin"
)


def _find_tool(name: str) -> str:
    on_path = shutil.which(name)
    if on_path:
        return on_path
    exe = HERMES_FFMPEG_DIR / f"{name}.exe"
    return str(exe) if exe.is_file() else name


def test_full_pipeline_work_dir_and_audit(tmp_path: Path) -> None:
    out_html = tmp_path / "index.html"
    work_dir = tmp_path / "work"
    doc = run_build_pipeline(
        BuildOptions(
            media_path=FIXTURES / "sample_15s.mp4",
            subtitle_paths=[FIXTURES / "dirty_sample.srt"],
            output_path=out_html,
            work_dir=work_dir,
            ffmpeg_bin=_find_tool("ffmpeg"),
            ffprobe_bin=_find_tool("ffprobe"),
        )
    )
    assert out_html.is_file()
    assert out_html.stat().st_size <= 2_500_000
    assert (work_dir / "source.json").is_file()
    assert (work_dir / "parsed.json").is_file()
    assert (work_dir / "atlas.json").is_file()

    html = out_html.read_text(encoding="utf-8")
    audited = audit_html(html)
    assert audited.doc_id == doc.doc_id
    assert "</script><img onerror" not in html


def test_audit_html_catches_security_and_quality_violations(tmp_path: Path) -> None:
    out_html = tmp_path / "ok.html"
    run_build_pipeline(
        BuildOptions(
            subtitle_paths=[FIXTURES / "dirty_youtube.vtt"],
            output_path=out_html,
            title="Clean Demo",
        )
    )
    good = out_html.read_text(encoding="utf-8")

    with pytest.raises(AuditError):
        audit_html(good + "A" * 2_600_000)
    with pytest.raises(AuditError):
        audit_html("<html><body>no doctype</body></html>")
    with pytest.raises(AuditError):
        audit_html(
            good.replace("</body>", '<script src="https://evil.example/x.js"></script></body>')
        )
    with pytest.raises(AuditError):
        audit_html(good.replace("Clean Demo", r"C:\\Users\\alice\\secret.mp4"))
    with pytest.raises(AuditError):
        audit_html(good.replace("Clean Demo", "/home/alice/secret.mp4"))
    with pytest.raises(AuditError):
        audit_html(good.replace("Clean Demo", "file:///C:/secret.mp4"))

    escaped = escape_json_for_html('{"x":"</script>&>\u2028"}')
    assert "<" not in escaped
    assert ">" not in escaped
    assert "&" not in escaped


def test_cli_build_audit_doctor_and_exit_codes(tmp_path: Path) -> None:
    runner = CliRunner()
    out_html = tmp_path / "cli_out.html"

    res_build = runner.invoke(
        app,
        ["build", str(FIXTURES / "dirty_youtube.vtt"), "-o", str(out_html), "--title", "CLI Test"],
    )
    assert res_build.exit_code == 0, res_build.output
    assert out_html.is_file()

    res_audit = runner.invoke(app, ["audit", str(out_html)])
    assert res_audit.exit_code == 0, res_audit.output

    res_doctor = runner.invoke(app, ["doctor"])
    assert res_doctor.exit_code == 0
    assert "clip-atlas:" in res_doctor.output

    res_missing = runner.invoke(app, ["build", str(tmp_path / "nope.mp4")])
    assert res_missing.exit_code == 2

    bad_html = tmp_path / "bad.html"
    bad_html.write_text("<html>not valid</html>", encoding="utf-8")
    res_bad_audit = runner.invoke(app, ["audit", str(bad_html)])
    assert res_bad_audit.exit_code == 4

    res_missing_audit = runner.invoke(app, ["audit", str(tmp_path / "nonexistent.html")])
    assert res_missing_audit.exit_code == 2
