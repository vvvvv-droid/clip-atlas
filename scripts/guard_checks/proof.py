from __future__ import annotations

import hashlib
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from guard_checks import CODE_TREE_TARGETS, run

PROOF_REGEX = re.compile(
    r"GUARD_PROOF:\s*sha=(?P<sha>[0-9a-f]+|uncommitted)\s*\|\s*"
    r"code_tree=(?P<code_tree>[0-9a-f]{16})\s*\|\s*"
    r"dirty=(?P<dirty>[01])\s*\|\s*"
    r"mode=(?P<mode>[a-z-]+)\s*\|\s*"
    r"utc=(?P<utc>\S+)\s*\|\s*"
    r"tests=(?P<tests>\S+)\s*\|\s*"
    r"branch_cov=(?P<cov>\S+)\s*\|\s*"
    r"sig=(?P<sig>[0-9a-f]{16})"
)
SHA_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")


def compute_code_tree_hash(*, quiet: bool = True) -> str:
    """Hash git tree/blob IDs of code/test/guard targets (immune to docs/ commits)."""
    parts: list[str] = []
    for target in CODE_TREE_TARGETS:
        res = run(["git", "rev-parse", f"HEAD:{target}"], quiet=quiet)
        obj = res.stdout.strip() if res.returncode == 0 else "missing"
        parts.append(f"{target}={obj}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def compute_proof_signature(code_tree: str, dirty: int, mode: str, tests: str, cov: str) -> str:
    payload = f"clip-atlas-v3|{code_tree}|{dirty}|{mode}|{tests}|{cov}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_pytest_passed_count(pytest_out: str) -> int | None:
    passed_matches = re.findall(r"(\d+)\s+passed", pytest_out)
    return int(passed_matches[-1]) if passed_matches else None


def _check_code_tree_cleanliness() -> list[str]:
    status = run(["git", "status", "--porcelain", "--", *CODE_TREE_TARGETS], quiet=True)
    if status.returncode != 0:
        return [f"Unable to verify working tree cleanliness (git rc={status.returncode})"]
    if status.stdout.strip():
        return [f"Uncommitted changes in code_tree targets:\n{status.stdout.strip()}"]
    return []


def _check_proof_metrics(
    tests: str, cov: str, min_cov: int | None, expected_tests: int | None
) -> list[str]:
    errs: list[str] = []
    if not tests.isdigit() or int(tests) <= 0:
        errs.append(f"GUARD_PROOF has invalid tests count '{tests}'")
    elif expected_tests is not None and int(tests) != expected_tests:
        errs.append(
            f"GUARD_PROOF tests={tests} does not match actual pytest run ({expected_tests})"
        )
    if min_cov is not None:
        cov_num = int(cov[:-1]) if cov.endswith("%") and cov[:-1].isdigit() else -1
        if cov_num < min_cov:
            errs.append(f"GUARD_PROOF branch_cov={cov} below required {min_cov}%")
    return errs


def verify_proof_in_file(
    doc_path: Path,
    *,
    expected_code_tree: str | None = None,
    expected_modes: set[str] | None = None,
    min_cov: int | None = None,
    expected_tests: int | None = None,
) -> list[str]:
    if not doc_path.exists():
        return [f"Proof document not found: {doc_path}"]
    text = doc_path.read_text(encoding="utf-8")
    matches = list(PROOF_REGEX.finditer(text))
    if not matches:
        return [f"No canonical v3 GUARD_PROOF found in {doc_path}"]
    m = matches[-1]
    sha, dirty, code_tree = m.group("sha"), int(m.group("dirty")), m.group("code_tree")
    mode, tests, cov, sig = m.group("mode"), m.group("tests"), m.group("cov"), m.group("sig")
    errors: list[str] = []
    if dirty != 0:
        errors.append(f"GUARD_PROOF has dirty={dirty} (must be 0)")
    if not SHA_HEX_RE.fullmatch(sha):
        errors.append(f"GUARD_PROOF has invalid commit sha '{sha}' (expected 7-40 hex chars)")
    errors.extend(_check_proof_metrics(tests, cov, min_cov, expected_tests))
    if expected_modes is not None and mode not in expected_modes:
        errors.append(f"GUARD_PROOF mode '{mode}' not allowed (expected {sorted(expected_modes)})")
    expected_sig = compute_proof_signature(code_tree, dirty, mode, tests, cov)
    if sig != expected_sig:
        errors.append(f"GUARD_PROOF signature mismatch (got {sig}, expected {expected_sig})")
    if expected_code_tree is None:
        errors.extend(_check_code_tree_cleanliness())
        actual_tree = compute_code_tree_hash()
    else:
        actual_tree = expected_code_tree
    if code_tree != actual_tree:
        errors.append(
            f"GUARD_PROOF code_tree mismatch (recorded={code_tree}, actual={actual_tree})"
        )
    return errors


def run_quality_commands(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    pytest_out = ""
    cmds = [
        [sys.executable, "-m", "ruff", "check", "."],
        [sys.executable, "-m", "ruff", "format", "--check", "."],
        [sys.executable, "-m", "mypy", "src", "tests", "scripts"],
        [
            sys.executable,
            "-m",
            "pytest",
            "--cov=clip_atlas",
            "--cov-branch",
            "--cov-fail-under=100",
        ],
    ]
    for cmd in cmds:
        res = run(cmd, quiet=quiet)
        if "pytest" in cmd:
            pytest_out = res.stdout
        if res.returncode != 0:
            tail = (res.stdout + "\n" + res.stderr).strip()[-1200:]
            errors.append(f"Command failed: {' '.join(cmd)}\n{tail}")
    return pytest_out, errors


def build_guard_proof(mode: str, pytest_out: str) -> str:
    sha = run(["git", "rev-parse", "--short", "HEAD"], quiet=True).stdout.strip() or "uncommitted"
    dirty = 1 if run(["git", "status", "--porcelain"], quiet=True).stdout.strip() else 0
    code_tree = compute_code_tree_hash(quiet=True)
    passed = extract_pytest_passed_count(pytest_out)
    cov_matches = re.findall(r"TOTAL\s+.*?(\d+%)", pytest_out)
    passed_count = str(passed) if passed is not None else "?"
    cov_pct = cov_matches[-1] if cov_matches else "?"
    utc_now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = compute_proof_signature(code_tree, dirty, mode, passed_count, cov_pct)
    return (
        f"GUARD_PROOF: sha={sha} | code_tree={code_tree} | dirty={dirty} | "
        f"mode={mode} | utc={utc_now} | tests={passed_count} | "
        f"branch_cov={cov_pct} | sig={sig}"
    )
