from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from guard_checks import (
    ATTEMPTS_FILE,
    CODE_TREE_TARGETS,
    EXIT_CIRCUIT_BREAKER,
    MAX_NIGHTLY_ATTEMPTS,
    MAX_PY_LINES,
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
    strip_js_comments_and_strings,
)
from guard_checks.git_ops import (
    _check_assert_weakening,
    check_anti_cheat,
    check_nightly_boundaries,
    check_shell_scripts,
    collect_mode_errors,
    preflight_circuit_breaker,
    resolve_current_branch,
    update_circuit_breaker,
)
from guard_checks.proof import (
    PROOF_REGEX,
    build_guard_proof,
    compute_code_tree_hash,
    compute_proof_signature,
    handle_verify_only,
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

__all__ = [
    "ATTEMPTS_FILE",
    "CODE_TREE_TARGETS",
    "EXIT_CIRCUIT_BREAKER",
    "MAX_NIGHTLY_ATTEMPTS",
    "MAX_PY_LINES",
    "PROOF_REGEX",
    "RED_ZONE_FILES",
    "RED_ZONE_PREFIXES",
    "ROOT",
    "_check_assert_weakening",
    "_check_guard_self",
    "build_guard_proof",
    "check_anti_cheat",
    "check_frontend_templates",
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
    "is_red_zone",
    "is_silent_except_handler",
    "main",
    "resolve_current_branch",
    "run",
    "strip_js_comments_and_strings",
    "update_circuit_breaker",
    "verify_proof_in_file",
]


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
    parser = argparse.ArgumentParser(description="clip-atlas v3.4 mechanical guard")
    parser.add_argument("--mode", choices=["dev", "nightly", "ci-nightly"], default="dev")
    parser.add_argument("--verify-proof", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    if args.verify_proof and args.mode == "dev":
        return handle_verify_only(args.verify_proof, as_json=args.as_json)

    blocked = preflight_circuit_breaker(args.mode)
    if blocked is not None:
        return blocked

    quiet = args.as_json
    branch, errors = collect_mode_errors(args.mode, quiet=quiet)
    errors.extend(check_python_architecture())
    errors.extend(check_frontend_templates(quiet=quiet))
    errors.extend(check_shell_scripts(quiet=quiet))
    if args.verify_proof:
        allowed_modes = {"nightly", "ci-nightly"} if args.mode == "ci-nightly" else None
        errors.extend(verify_proof_in_file(args.verify_proof, expected_modes=allowed_modes))
    pytest_out, cmd_errors = run_quality_commands(quiet=quiet)
    errors.extend(cmd_errors)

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


if __name__ == "__main__":
    raise SystemExit(main())
