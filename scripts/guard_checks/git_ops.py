from __future__ import annotations

import json
import os
import re
import shutil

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

DIFF_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"^\+.*#\s*type:\s*ignore\b", "# type: ignore added"),
    (r"^\+.*#\s*(ruff:\s*)?noqa\b", "# noqa added"),
    (r"^\+.*#\s*fmt:\s*off\b", "# fmt: off added"),
    (r"^\+.*#\s*pragma:\s*no\s*cover\b", "# pragma: no cover added"),
    (r"^\+.*(pytest\.mark\.(skip|skipif|xfail)|@unittest\.skip)", "Skipped/xfail test added"),
    (r"^\+\s*assert\s+(True|1)\s*$", "Dummy assert True/1 added"),
    (r"^-\s*def\s+test_", "Existing test function deleted or renamed"),
]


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
    diff_res = run(["git", "diff", base_ref, "--", "src/", "tests/"], quiet=quiet)
    if diff_res.returncode == 0:
        for pattern, msg in DIFF_ANTI_CHEAT:
            if re.search(pattern, diff_res.stdout, re.MULTILINE):
                errors.append(f"Anti-cheat rule triggered: {msg}")
    test_diff = run(["git", "diff", base_ref, "--", "tests/"], quiet=quiet)
    if test_diff.returncode == 0:
        errors.extend(_check_assert_weakening(test_diff.stdout))
    return errors


def _count_yellow_zone_lines(*, quiet: bool = False) -> int:
    stat_res = run(["git", "diff", "--numstat", "origin/dev", "--", "src/"], quiet=quiet)
    total = 0
    for line in stat_res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= MIN_NUMSTAT_PARTS and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard", "src/"], quiet=quiet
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


def check_nightly_boundaries(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    branch = resolve_current_branch(quiet=quiet)
    if not branch.startswith("nightly/"):
        errors.append(f"Nightly mode requires 'nightly/*' branch, got '{branch}'")
    ancestor_res = run(["git", "merge-base", "--is-ancestor", "origin/dev", "HEAD"], quiet=quiet)
    if ancestor_res.returncode != 0:
        errors.append("Branch is not based on latest origin/dev; run git fetch && recreate branch")
    changed = run(["git", "diff", "--name-only", "origin/dev"], quiet=quiet).stdout.splitlines()
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"], quiet=quiet).stdout
    for rel_path in [*changed, *untracked.splitlines()]:
        if is_red_zone(rel_path):
            errors.append(
                f"RED ZONE violation: {rel_path} cannot be modified/added in nightly mode"
            )
    fixtures_cmd = [
        "git",
        "diff",
        "--diff-filter=MD",
        "--name-only",
        "origin/dev",
        "--",
        "tests/fixtures/",
    ]
    if run(fixtures_cmd, quiet=quiet).stdout.strip():
        errors.append("Golden fixtures violation: modifying/deleting tests/fixtures/* is forbidden")
    del_cmd = ["git", "diff", "--diff-filter=D", "--name-only", "origin/dev", "--", "tests/"]
    if run(del_cmd, quiet=quiet).stdout.strip():
        errors.append("Test deletion violation: deleting existing files under tests/ is forbidden")
    total_changed = _count_yellow_zone_lines(quiet=quiet)
    if total_changed > MAX_NIGHTLY_YELLOW_CHANGED_LINES:
        errors.append(
            f"Yellow zone diff limit exceeded ({total_changed} > "
            f"{MAX_NIGHTLY_YELLOW_CHANGED_LINES} lines)"
        )
    return branch, errors


def _read_attempts() -> dict[str, int]:
    if not ATTEMPTS_FILE.exists():
        return {}
    try:
        raw = json.loads(ATTEMPTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}


def update_circuit_breaker(branch: str, *, passed: bool) -> int:
    data = _read_attempts()
    data[branch] = 0 if passed else data.get(branch, 0) + 1
    ATTEMPTS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data[branch]


def resolve_dev_base_ref(*, quiet: bool = False) -> str | None:
    if run(["git", "rev-parse", "--verify", "origin/dev"], quiet=quiet).returncode == 0:
        return "origin/dev"
    if run(["git", "rev-parse", "--verify", "HEAD"], quiet=quiet).returncode == 0:
        return "HEAD"
    return None


def collect_mode_errors(mode: str, *, quiet: bool = False) -> tuple[str, list[str]]:
    if mode in {"nightly", "ci-nightly"}:
        branch, errors = check_nightly_boundaries(quiet=quiet)
        errors.extend(check_anti_cheat("origin/dev", quiet=quiet))
        return branch, errors
    base_ref = resolve_dev_base_ref(quiet=quiet)
    if not base_ref:
        return "", []
    errors = check_anti_cheat(base_ref, quiet=quiet)
    red_touched = [
        p
        for p in run(["git", "diff", "--name-only", base_ref], quiet=quiet).stdout.splitlines()
        if is_red_zone(p)
    ]
    if red_touched and not quiet:
        print(f"[NOTICE] Red-zone files modified in dev (record ADR): {red_touched}")
    return "", errors


def preflight_circuit_breaker(mode: str) -> int | None:
    if mode != "nightly":
        return None
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=True).stdout.strip()
    attempts = _read_attempts().get(branch, 0)
    if attempts >= MAX_NIGHTLY_ATTEMPTS:
        print(
            f"[CIRCUIT_BREAKER_OPEN] Branch '{branch}' already reached "
            f"{attempts}/{MAX_NIGHTLY_ATTEMPTS} failures. Rollback src/ and escalate."
        )
        return EXIT_CIRCUIT_BREAKER
    return None
