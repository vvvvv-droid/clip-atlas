from __future__ import annotations

import json
import re
from pathlib import Path

from guard_checks import ROOT

STALE_DOC_PATTERNS: list[tuple[str, str]] = [
    (r"HEAD:scripts/guard\.py\b", "Stale code_tree ref: use 'HEAD:scripts'"),
    (r"mypy\s+src\s+tests\s+scripts/guard\.py\b", "Stale mypy ref: use 'mypy src tests scripts'"),
    (
        r"`src/`\s*\+\s*`tests/`\s*\+\s*`scripts/guard\.py`",
        "Stale mypy scope ref: use '`src/` + `tests/` + `scripts/`'",
    ),
    (
        r"`src/`,\s*`tests/`,\s*`pyproject\.toml`,\s*(?:and\s+)?`scripts/guard\.py`",
        "Stale code_tree doc ref: use '`scripts/`' instead of '`scripts/guard.py`'",
    ),
]

FRONTEND_CONTRACTS: tuple[tuple[str, str, str], ...] = (
    ("base.html", 'id="toggle-follow-btn"', "Missing UX control #toggle-follow-btn in base.html"),
    ("base.html", 'id="export-html-btn"', "Missing UX control #export-html-btn in base.html"),
    ("base.html", 'id="cue-list"', "Missing UX control #cue-list in base.html"),
    ("base.html", 'id="chapter-list"', "Missing UX control #chapter-list in base.html"),
    ("base.html", 'id="keyframe-wall"', "Missing UX control #keyframe-wall in base.html"),
    ("base.html", 'id="search-input"', "Missing UX control #search-input in base.html"),
    ("base.html", 'id="storage-banner"', "Missing UX control #storage-banner in base.html"),
    ("style.css", "content-visibility: auto", "Missing perf rule content-visibility: auto"),
    ("style.css", "position: sticky", "Missing UX rule position: sticky in style.css"),
    ("js/views.js", "findActiveCueIndex", "Missing binary playback sync in views.js"),
    ("js/views.js", "closest(", "Missing event delegation closest() in views.js"),
    ("js/notes.js", "exportAnnotatedHtml", "Missing offline exportAnnotatedHtml in notes.js"),
)


def check_docs_and_skills_sync(repo_root: Path | None = None) -> list[str]:
    base = repo_root if repo_root is not None else ROOT
    errors: list[str] = []
    targets = [
        base / "AGENTS.md",
        base / "docs" / "GUARD_AND_SETUP.md",
        *sorted((base / "skills").glob("*/SKILL.md")),
    ]
    for path in targets:
        if not path.is_file():
            continue
        rel = path.relative_to(base).as_posix()
        text = path.read_text(encoding="utf-8")
        for pattern, msg in STALE_DOC_PATTERNS:
            if re.search(pattern, text):
                errors.append(f"Doc/skill sync violation in {rel}: {msg}")

    snap = base / "tests" / "fixtures" / "atlas_schema.snapshot.json"
    if not snap.is_file():
        errors.append("Missing golden schema snapshot: tests/fixtures/atlas_schema.snapshot.json")
    else:
        try:
            data = json.loads(snap.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in atlas_schema.snapshot.json: {exc}")
        else:
            ver = data.get("properties", {}).get("schema_version", {}).get("default")
            if ver != "1.1":
                errors.append(f"Schema snapshot version drift: expected '1.1', got {ver!r}")
    return errors


HERMES_VPS_CONTRACTS: tuple[tuple[str, str, str], ...] = (
    ("vps/run-nightly.sh", "env -u GH_TOKEN", "Hermes sessions must strip GH_TOKEN"),
    ("vps/run-nightly.sh", "GIT_TERMINAL_PROMPT=0", "Hermes sessions must disable git prompt"),
    ("vps/run-nightly.sh", "GIT_AUTHOR_NAME=", "Must configure fallback git commit identity"),
    ("vps/run-nightly.sh", "core.hooksPath=/dev/null", "Push must disable mutable repo hooks"),
    ("vps/run-nightly.sh", "timeout -k 30", "Hermes timeout must send SIGKILL grace fallback"),
    ("vps/run-nightly.sh", "9>&-", "Hermes child processes must close flock FD 9"),
    ("vps/run-nightly.sh", "--max-time 20", "Notifications curl must set explicit timeouts"),
    (
        "vps/run-nightly.sh",
        "! -L docs/NIGHTLY_REPORT.md",
        "Must reject symlinked docs/NIGHTLY_REPORT.md",
    ),
    (
        "vps/run-nightly.sh",
        "CLIP_ATLAS_ATTEMPTS_FILE=",
        "Circuit breaker state must live outside repo root",
    ),
    ("vps/run-nightly.sh", "trap restore_clean_dev EXIT", "Missing EXIT trap self-healing"),
    ("vps/run-nightly.sh", "git show-ref", "Session 2 snapshot must monitor git refs"),
    ("vps/run-nightly.sh", "git diff --cached", "Session 2 snapshot must monitor staged index"),
    ("vps/run-nightly.sh", "chmod a-w", "Proof artifacts must be read-only during Session 2"),
    (
        "vps/run-nightly.sh",
        '[[ "${BRANCH}" == nightly/* ]]',
        "Push must assert nightly/* branch prefix",
    ),
    ("vps/setup-vps.sh", "json.dumps(", "YAML profile generation must escape values safely"),
    ("vps/setup-vps.sh", "umask 077", "Profile .env secret files must be created under umask 077"),
    ("vps/run-nightly.sh", "PAUSE_NIGHTLY", "Missing PAUSE_NIGHTLY kill switch"),
    ("vps/run-nightly.sh", "http.lowSpeedLimit=", "Missing Git HTTP low-speed timeout protection"),
    ("vps/run-nightly.sh", "BatchMode=yes", "Missing non-interactive SSH BatchMode protection"),
    ("vps/run-nightly.sh", "NOTIFIED=", "Missing crash notification guard state NOTIFIED"),
    ("vps/run-nightly.sh", "S1_COMMITS=", "Missing S1_COMMITS gate to skip Session 2 on failure"),
    (
        "vps/run-nightly.sh",
        "Escalation / Circuit Breaker",
        "Missing circuit-breaker Escalation Draft PR channel",
    ),
    (
        "vps/register-cron.sh",
        "clip-atlas-v3-nightly:${SLOT}",
        "Missing multi-slot cron tag isolation",
    ),
    (
        "vps/profile-deepseek-fixer.config.yaml",
        "_config_version: 12",
        "DeepSeek profile template must declare _config_version: 12",
    ),
    (
        "vps/profile-glm-auditor.config.yaml",
        "_config_version: 12",
        "GLM profile template must declare _config_version: 12",
    ),
)


def check_hermes_vps_boundaries(repo_root: Path | None = None) -> list[str]:
    """Verify VPS Hermes dual-session isolation and zero-trust security invariants."""
    base = repo_root if repo_root is not None else ROOT
    cache: dict[str, str] = {}
    errors: list[str] = []
    for rel_path, token, message in HERMES_VPS_CONTRACTS:
        if rel_path not in cache:
            target = base / rel_path
            cache[rel_path] = target.read_text(encoding="utf-8") if target.is_file() else ""
        if not cache[rel_path]:
            errors.append(f"Missing Hermes VPS script: {rel_path}")
        elif token not in cache[rel_path]:
            errors.append(f"Hermes VPS boundary violation ({rel_path}): {message}")
    return errors


def check_frontend_ux_and_perf_contracts(repo_root: Path | None = None) -> list[str]:
    base = repo_root if repo_root is not None else ROOT
    tpl = base / "src" / "clip_atlas" / "render" / "templates"
    cache: dict[str, str] = {}
    errors: list[str] = []
    for rel_path, token, message in FRONTEND_CONTRACTS:
        if rel_path not in cache:
            target = tpl / rel_path
            cache[rel_path] = target.read_text(encoding="utf-8") if target.is_file() else ""
        if cache[rel_path] and token not in cache[rel_path]:
            errors.append(f"Frontend contract violation ({rel_path}): {message}")
    return errors
