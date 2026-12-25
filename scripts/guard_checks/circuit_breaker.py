from __future__ import annotations

import json
import os
from pathlib import Path

from guard_checks import ATTEMPTS_FILE, EXIT_CIRCUIT_BREAKER, MAX_NIGHTLY_ATTEMPTS, run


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
    path.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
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
