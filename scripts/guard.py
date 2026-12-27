from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from guard_checks import (
    CODE_TREE_TARGETS,
    EXIT_CIRCUIT_BREAKER,
    HANDOFF_DOC,
    MAX_GUARD_MODULE_LINES,
    MAX_NIGHTLY_ATTEMPTS,
    RED_ZONE_FILES,
    RED_ZONE_PREFIXES,
    ROOT,
    is_red_zone,
    run,
)
from guard_checks.frontend import (
    check_frontend_templates,
    check_js_content,
    check_js_module_contracts,
)
from guard_checks.git_ops import (
    _check_assert_weakening,
    check_anti_cheat,
    check_nightly_boundaries,
    check_shell_scripts,
    is_nightly_allowed,
    preflight_circuit_breaker,
    resolve_current_branch,
    resolve_dev_ref,
    resolve_env_base_ref,
    update_circuit_breaker,
)
from guard_checks.js_lexer import strip_js_comments_and_strings
from guard_checks.proof import (
    build_guard_proof,
    compute_code_tree_hash,
    compute_proof_signature,
    extract_pytest_passed_count,
    run_quality_commands,
    verify_proof_in_file,
)
from guard_checks.py_arch import (
    _check_guard_self,
    check_orphan_python_modules,
    check_py_source_file,
    check_python_architecture,
    check_test_ast_file,
    extract_imported_layers,
)
from guard_checks.py_safety import is_silent_except_handler
from guard_checks.repo_sync import (
    check_docs_and_skills_sync,
    check_frontend_ux_and_perf_contracts,
    check_hermes_vps_boundaries,
)


def _resolve_dev_base_ref(*, quiet: bool = False) -> str | None:
    env_ref = resolve_env_base_ref(quiet=quiet)
    if env_ref:
        return env_ref
    dev_ref = resolve_dev_ref()
    if run(["git", "rev-parse", "--verify", dev_ref], quiet=quiet).returncode == 0:
        return dev_ref
    if run(["git", "rev-parse", "--verify", "HEAD"], quiet=quiet).returncode == 0:
        return "HEAD"
    return None


def _doc_proof_policy(doc_path: Path, mode: str) -> tuple[set[str] | None, int]:
    if mode == "ci-nightly" or doc_path.name == "NIGHTLY_REPORT.md":
        return {"nightly", "ci-nightly"}, 100
    if mode == "ci-dev" or doc_path.name == "HANDOFF.md":
        return {"dev"}, 100
    return None, 100


def _collect_mode_errors(mode: str, *, quiet: bool = False) -> tuple[str, list[str]]:
    if mode in {"nightly", "ci-nightly"}:
        branch, errors = check_nightly_boundaries(mode=mode, quiet=quiet)
        errors.extend(check_anti_cheat(resolve_dev_ref(), quiet=quiet))
        return branch, errors
    base_ref = _resolve_dev_base_ref(quiet=quiet)
    if not base_ref:
        return "", []
    errors = check_anti_cheat(base_ref, quiet=quiet)
    changed = run(["git", "diff", "--name-only", base_ref], quiet=quiet).stdout.splitlines()
    infra_red = [p for p in changed if is_red_zone(p) and p.replace("\\", "/") != HANDOFF_DOC]
    if infra_red and not quiet:
        print(f"[RED-ZONE INFRA] Infrastructure red-zone modified in dev (record ADR): {infra_red}")
    if HANDOFF_DOC in {p.replace("\\", "/") for p in changed} and not quiet:
        print(f"[HANDOFF] Routine handoff update detected: {HANDOFF_DOC}")
    return "", errors


def _handle_verify_only(doc_path: Path, *, as_json: bool) -> int:
    allowed_modes, min_cov = _doc_proof_policy(doc_path, "dev")
    proof_errors = verify_proof_in_file(doc_path, expected_modes=allowed_modes, min_cov=min_cov)
    if as_json:
        print(json.dumps({"ok": not proof_errors, "errors": proof_errors}, indent=2))
    elif proof_errors:
        for err in proof_errors:
            print(f"[FAIL] {err}")
    else:
        print(f"[PASS] Canonical GUARD_PROOF verified in {doc_path}")
    return 1 if proof_errors else 0


def _emit_failure(mode: str, branch: str, errors: list[str], *, as_json: bool) -> int:
    is_nightly = mode == "nightly" and bool(branch)
    attempts = update_circuit_breaker(branch, passed=False) if is_nightly else 0
    if as_json:
        payload = {"ok": False, "mode": mode, "attempts": attempts, "errors": errors}
        print(json.dumps(payload, indent=2))
    else:
        print("\n=== GUARD FAILED ===")
        for err in errors:
            print(f"[FAIL] {err}")
        if is_nightly:
            print(f"[NIGHTLY_ATTEMPT] {attempts}/{MAX_NIGHTLY_ATTEMPTS}")
            if attempts >= MAX_NIGHTLY_ATTEMPTS:
                print("[CIRCUIT_BREAKER_OPEN] Max attempts reached. Run `git checkout -- src/`.")
    return EXIT_CIRCUIT_BREAKER if attempts >= MAX_NIGHTLY_ATTEMPTS else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="clip-atlas v3.6 mechanical guard")
    parser.add_argument("--mode", choices=["dev", "ci-dev", "nightly", "ci-nightly"], default="dev")
    parser.add_argument("--verify-proof", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    if args.verify_proof and args.mode == "dev":
        return _handle_verify_only(args.verify_proof, as_json=args.as_json)

    blocked = preflight_circuit_breaker(args.mode, as_json=args.as_json)
    if blocked is not None:
        return blocked

    quiet = args.as_json
    branch, errors = _collect_mode_errors(args.mode, quiet=quiet)
    errors.extend(check_python_architecture())
    errors.extend(check_frontend_templates(quiet=quiet))
    errors.extend(check_frontend_ux_and_perf_contracts())
    errors.extend(check_docs_and_skills_sync())
    errors.extend(check_hermes_vps_boundaries())
    errors.extend(check_shell_scripts(quiet=quiet))
    pytest_out, cmd_errors = run_quality_commands(quiet=quiet)
    errors.extend(cmd_errors)
    if args.verify_proof:
        allowed_modes, min_cov = _doc_proof_policy(args.verify_proof, args.mode)
        actual_tests = (
            extract_pytest_passed_count(pytest_out)
            if args.mode in {"ci-dev", "ci-nightly"}
            else None
        )
        errors.extend(
            verify_proof_in_file(
                args.verify_proof,
                expected_modes=allowed_modes,
                min_cov=min_cov,
                expected_tests=actual_tests,
            )
        )

    if errors:
        return _emit_failure(args.mode, branch, errors, as_json=args.as_json)

    if args.mode == "nightly" and branch:
        update_circuit_breaker(branch, passed=True)
    proof = build_guard_proof(args.mode, pytest_out)
    if args.as_json:
        print(json.dumps({"ok": True, "mode": args.mode, "proof": proof}, indent=2))
    else:
        print("\n=== GUARD PASSED ===")
        print(proof)
    return 0


__all__ = [
    "CODE_TREE_TARGETS",
    "HANDOFF_DOC",
    "MAX_GUARD_MODULE_LINES",
    "RED_ZONE_FILES",
    "RED_ZONE_PREFIXES",
    "ROOT",
    "_check_assert_weakening",
    "_check_guard_self",
    "_doc_proof_policy",
    "_handle_verify_only",
    "_resolve_dev_base_ref",
    "build_guard_proof",
    "check_anti_cheat",
    "check_docs_and_skills_sync",
    "check_frontend_templates",
    "check_frontend_ux_and_perf_contracts",
    "check_hermes_vps_boundaries",
    "check_js_content",
    "check_js_module_contracts",
    "check_nightly_boundaries",
    "check_orphan_python_modules",
    "check_py_source_file",
    "check_python_architecture",
    "check_shell_scripts",
    "check_test_ast_file",
    "compute_code_tree_hash",
    "compute_proof_signature",
    "extract_imported_layers",
    "extract_pytest_passed_count",
    "is_nightly_allowed",
    "is_red_zone",
    "is_silent_except_handler",
    "main",
    "resolve_current_branch",
    "resolve_env_base_ref",
    "run",
    "strip_js_comments_and_strings",
    "update_circuit_breaker",
    "verify_proof_in_file",
]

if __name__ == "__main__":
    raise SystemExit(main())
