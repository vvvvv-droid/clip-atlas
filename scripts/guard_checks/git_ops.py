from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from guard_checks import (
    ATTEMPTS_FILE,
    EXIT_CIRCUIT_BREAKER,
    MAX_NIGHTLY_ATTEMPTS,
    MAX_NIGHTLY_YELLOW_CHANGED_LINES,
    MIN_NUMSTAT_PARTS,
    ROOT,
    is_red_zone,
    run,
)

NIGHTLY_GREEN_FILES = {
    "docs/NIGHTLY_REPORT.md",
    "docs/CHANGELOG.md",
    "docs/DEFECT_LEDGER.md",
}
MIN_NIGHTLY_NEW_TESTS = 2
# --no-renames exposes deleted red-zone paths; --text defeats `-diff` attributes
# (binary suppression) that --no-ext-diff/--no-textconv alone do not override.
SAFE_DIFF = ["--no-renames", "--no-ext-diff", "--no-textconv", "--text"]
GIT_Q = ["git", "-c", "core.quotePath=false"]

DIFF_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"^\+.*#\s*type:\s*ignore\b", "# type: ignore added"),
    (r"^\+.*#\s*(ruff:\s*)?noqa\b", "# noqa added"),
    (r"^\+.*#\s*fmt:\s*off\b", "# fmt: off added"),
    (r"^\+.*#\s*pragma:\s*no\s*cover\b", "# pragma: no cover added"),
    (
        r"""^\+(?:[^"'#\n]|"[^"\n]*"|'[^'\n]*')*"""
        r"(pytest\.mark\.(skip|skipif|xfail)|pytest\.skip\s*\(|@unittest\.skip)",
        "Skipped/xfail test added",
    ),
    (r"^\+\s*assert\s+(True|1)\s*$", "Dummy assert True/1 added"),
    (r"^-\s*(?:async\s+)?def\s+test_", "Existing test function deleted or renamed"),
]


def resolve_dev_ref() -> str:
    branch = os.environ.get("DEV_BRANCH", "dev").strip() or "dev"
    return f"origin/{branch}"


def is_nightly_allowed(rel_path: str) -> bool:
    """Strict allowlist for nightly/* branches: only Yellow src/ and Green tests/+docs."""
    norm = rel_path.replace("\\", "/")
    if is_red_zone(norm):
        return False
    return (
        norm.startswith("src/clip_atlas/")
        or norm.startswith("tests/")
        or norm in NIGHTLY_GREEN_FILES
    )


def check_shell_scripts(*, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    sh_files = [
        *sorted((ROOT / "vps").glob("*.sh")),
        *sorted((ROOT / "scripts").glob("*.sh")),
    ]
    bash_bin = shutil.which("bash")
    for sh_file in sh_files:
        rel_posix = sh_file.relative_to(ROOT).as_posix()
        raw = sh_file.read_bytes()
        if b"\r" in raw:
            errors.append(
                f"CRLF line endings forbidden in shell script (breaks Linux VPS): {rel_posix}"
            )
        text = raw.decode("utf-8", errors="replace")
        if not text.startswith("#!/usr/bin/env "):
            errors.append(f"Shell script missing '#!/usr/bin/env ...' shebang: {rel_posix}")
        if bash_bin:
            res = run([bash_bin, "-n", str(sh_file)], timeout=15, quiet=quiet)
            if res.returncode != 0:
                errors.append(f"Shell syntax error in {rel_posix}:\n{res.stderr.strip()}")
    return errors


def _check_assert_weakening(test_diff: str) -> list[str]:
    assert_pat = r"(?:assert\b|pytest\.raises\b)"
    removed = len(re.findall(rf"^-\s*(?:with\s+)?{assert_pat}", test_diff, re.MULTILINE))
    added = len(re.findall(rf"^\+\s*(?:with\s+)?{assert_pat}", test_diff, re.MULTILINE))
    if removed > added:
        return [
            f"Assertion weakening detected in tests/: removed {removed} checks vs added {added}"
        ]
    return []


def check_anti_cheat(base_ref: str, *, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    diff_res = run(["git", "diff", *SAFE_DIFF, base_ref, "--", "src/", "tests/"], quiet=quiet)
    if diff_res.returncode == 0:
        for pattern, msg in DIFF_ANTI_CHEAT:
            if re.search(pattern, diff_res.stdout, re.MULTILINE):
                errors.append(f"Anti-cheat rule triggered: {msg}")
    test_diff = run(["git", "diff", *SAFE_DIFF, base_ref, "--", "tests/"], quiet=quiet)
    if test_diff.returncode == 0:
        errors.extend(_check_assert_weakening(test_diff.stdout))
    return errors


def _count_yellow_zone_lines(*, base_ref: str = "origin/dev", quiet: bool = False) -> int:
    stat_res = run(
        [*GIT_Q, "diff", "--numstat", *SAFE_DIFF, base_ref, "--", "src/"],
        quiet=quiet,
    )
    total = 0
    for line in stat_res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= MIN_NUMSTAT_PARTS and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    untracked = run(
        ["git", "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "src/"],
        quiet=quiet,
    ).stdout
    for rel_str in untracked.splitlines():
        p = ROOT / rel_str
        if p.is_file():
            total += len(p.read_text(encoding="utf-8", errors="replace").splitlines())
    return total


def resolve_current_branch(*, quiet: bool = False) -> str:
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=quiet).stdout.strip()
    if branch == "HEAD":
        return os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME") or branch
    return branch


def _check_ci_nightly_deliverables(
    *, base_ref: str = "origin/dev", quiet: bool = False
) -> list[str]:
    errs: list[str] = []
    if run(["git", "status", "--porcelain"], quiet=quiet).stdout.strip():
        errs.append("ci-nightly requires a completely clean working tree (dirty=0)")
    count_res = run(["git", "rev-list", "--count", f"{base_ref}..HEAD"], quiet=quiet)
    commits = int(count_res.stdout.strip()) if count_res.stdout.strip().isdigit() else 0
    if commits < 1:
        errs.append(f"Nightly branch has 0 commits ahead of {base_ref} (zero-output audit blocked)")
    test_diff = run(["git", "diff", *SAFE_DIFF, base_ref, "--", "tests/"], quiet=quiet).stdout
    added_tests = len(re.findall(r"^\+\s*(?:async\s+)?def\s+test_", test_diff, re.MULTILINE))
    if added_tests < MIN_NIGHTLY_NEW_TESTS:
        errs.append(
            f"Nightly zero-output violation: added {added_tests} test functions "
            f"(minimum {MIN_NIGHTLY_NEW_TESTS} required)"
        )
    return errs


def check_nightly_boundaries(
    *, mode: str = "nightly", quiet: bool = False
) -> tuple[str, list[str]]:
    errors: list[str] = []
    base_ref = resolve_dev_ref()
    branch = resolve_current_branch(quiet=quiet)
    if not branch.startswith("nightly/"):
        errors.append(f"Nightly mode requires 'nightly/*' branch, got '{branch}'")
    ancestor_res = run(["git", "merge-base", "--is-ancestor", base_ref, "HEAD"], quiet=quiet)
    if ancestor_res.returncode != 0:
        errors.append(f"Branch is not based on latest {base_ref}; run git fetch && recreate branch")
    changed = run(
        ["git", "-c", "core.quotePath=false", "diff", *SAFE_DIFF, "--name-only", base_ref],
        quiet=quiet,
    ).stdout.splitlines()
    untracked = run(
        ["git", "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard"],
        quiet=quiet,
    ).stdout
    for rel_path in [*changed, *untracked.splitlines()]:
        if is_red_zone(rel_path):
            errors.append(
                f"RED ZONE violation: {rel_path} cannot be modified/added in nightly mode"
            )
        elif not is_nightly_allowed(rel_path):
            errors.append(
                f"Unauthorized zone violation: {rel_path} is outside nightly Yellow/Green allowlist"
            )
    fixtures_cmd = ["git", "diff", *SAFE_DIFF, "--diff-filter=MDT", "--name-only"]
    fixtures_cmd += [base_ref, "--", "tests/fixtures/"]
    if run(fixtures_cmd, quiet=quiet).stdout.strip():
        errors.append("Golden fixtures violation: modifying/deleting tests/fixtures/* is forbidden")
    del_cmd = ["git", "diff", *SAFE_DIFF, "--diff-filter=D", "--name-only"]
    del_cmd += [base_ref, "--", "tests/"]
    if run(del_cmd, quiet=quiet).stdout.strip():
        errors.append("Test deletion violation: deleting existing files under tests/ is forbidden")
    total_changed = _count_yellow_zone_lines(base_ref=base_ref, quiet=quiet)
    if total_changed > MAX_NIGHTLY_YELLOW_CHANGED_LINES:
        errors.append(
            f"Yellow zone diff limit exceeded ({total_changed} > "
            f"{MAX_NIGHTLY_YELLOW_CHANGED_LINES} lines)"
        )
    if mode == "ci-nightly":
        errors.extend(_check_ci_nightly_deliverables(base_ref=base_ref, quiet=quiet))
    return branch, errors


def _resolve_attempts_file() -> Path:
    override = os.environ.get("CLIP_ATLAS_ATTEMPTS_FILE", "").strip()
    return Path(override) if override else ATTEMPTS_FILE


def _read_attempts() -> dict[str, int]:
    path = _resolve_attempts_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}


def update_circuit_breaker(branch: str, *, passed: bool) -> int:
    path = _resolve_attempts_file()
    data = _read_attempts()
    data[branch] = 0 if passed else data.get(branch, 0) + 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data[branch]


def preflight_circuit_breaker(mode: str, *, as_json: bool = False) -> int | None:
    if mode != "nightly":
        return None
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=True).stdout.strip()
    attempts = _read_attempts().get(branch, 0)
    if attempts >= MAX_NIGHTLY_ATTEMPTS:
        msg = (
            f"[CIRCUIT_BREAKER_OPEN] Branch '{branch}' already reached "
            f"{attempts}/{MAX_NIGHTLY_ATTEMPTS} failures. Rollback src/ and escalate."
        )
        if as_json:
            payload = {"ok": False, "mode": mode, "circuit_breaker": True, "errors": [msg]}
            print(json.dumps(payload, indent=2))
        else:
            print(msg)
        return EXIT_CIRCUIT_BREAKER
    return None
