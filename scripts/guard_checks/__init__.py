from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ATTEMPTS_FILE = ROOT / ".nightly_attempts.json"
HANDOFF_DOC = "docs/HANDOFF.md"

RED_ZONE_FILES = {
    "AGENTS.md",
    "pyproject.toml",
    ".gitattributes",
    ".editorconfig",
    ".gitignore",
    "scripts/guard.py",
    "scripts/pre-push.sh",
    "docs/SPEC.md",
    "docs/TASKS.md",
    HANDOFF_DOC,
    "docs/GUARD_AND_SETUP.md",
    "src/clip_atlas/schema.py",
    "src/clip_atlas/errors.py",
    "src/clip_atlas/render/templates/style.css",
}
RED_ZONE_PREFIXES = (".github/workflows/", "vps/", "skills/", "scripts/")
# Dangerous at any depth: subdir .gitattributes/-ignore can suppress diffs or
# hide files; conftest/sitecustomize execute code at test/interpreter startup.
RED_ZONE_BASENAMES = {
    ".gitattributes",
    ".gitignore",
    ".gitmodules",
    "conftest.py",
    "sitecustomize.py",
    "usercustomize.py",
}
LAYERS = {"sources", "ingest", "analyze", "render"}
ORCHESTRATORS = {"pipeline", "cli"}
CORE_ISOLATED_MODULES = {"schema.py", "errors.py"}
FORBIDDEN_CORE_IMPORTS = LAYERS | ORCHESTRATORS
FORBIDDEN_LAYER_UPWARD_IMPORTS = LAYERS | ORCHESTRATORS
CODE_TREE_TARGETS = ("src", "tests", "pyproject.toml", "scripts")

MAX_PY_LINES = 350
MAX_GUARD_MODULE_LINES = 260
MAX_TEST_PY_LINES = 400
MAX_CLI_LINES = 120
MAX_FUNC_LINES = 60
MAX_TEST_FUNC_LINES = 85
MAX_HTML_LINES = 150
MAX_CSS_LINES = 350
MAX_JS_LINES = 250
MAX_JS_FUNC_LINES = 60
MAX_NIGHTLY_YELLOW_CHANGED_LINES = 150
MAX_NIGHTLY_ATTEMPTS = 3
EXIT_CIRCUIT_BREAKER = 5
MIN_LAYER_PARTS = 2
MIN_SUBMODULE_PARTS = 3
MIN_NUMSTAT_PARTS = 2

REPO_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"#\s*type:\s*ignore\b", "# type: ignore forbidden"),
    (r"#\s*(ruff:\s*)?noqa\b", "# noqa forbidden"),
    (r"#\s*fmt:\s*off\b", "# fmt: off forbidden"),
    (r"#\s*pragma:\s*no\s*cover\b", "# pragma: no cover forbidden"),
    (r"(pytest\.mark\.(skip|skipif|xfail)|@unittest\.skip)", "Skipped/xfail test forbidden"),
]


def run(
    cmd: list[str], timeout: int = 300, *, quiet: bool = False
) -> subprocess.CompletedProcess[str]:
    if not quiet:
        print(f"$ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def is_red_zone(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return (
        norm in RED_ZONE_FILES
        or norm.startswith(RED_ZONE_PREFIXES)
        or norm.rsplit("/", 1)[-1] in RED_ZONE_BASENAMES
    )
