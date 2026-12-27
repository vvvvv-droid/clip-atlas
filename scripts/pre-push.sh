#!/usr/bin/env sh
# Install to .git/hooks/pre-push (chmod +x .git/hooks/pre-push)
set -eu

if [ -x ".venv/Scripts/python.exe" ]; then
  PY=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
else
  PY="python"
fi

ZERO_SHA="0000000000000000000000000000000000000000"

check_branch() {
  case "$1" in
    nightly/*)
      echo "[pre-push] Nightly branch ($1) -> enforcing ci-nightly guard + NIGHTLY_REPORT proof"
      "$PY" scripts/guard.py --mode ci-nightly --verify-proof docs/NIGHTLY_REPORT.md
      ;;
    main|dev)
      echo "[pre-push] Branch ($1) -> enforcing full dev guard + HANDOFF proof"
      "$PY" scripts/guard.py --mode dev
      "$PY" scripts/guard.py --verify-proof docs/HANDOFF.md
      ;;
    *)
      "$PY" scripts/guard.py --mode dev
      ;;
  esac
}

FOUND_REF=0
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "${local_ref:-}" ] && continue
  FOUND_REF=1
  if [ "$local_sha" = "$ZERO_SHA" ]; then
    echo "[pre-push] Remote branch delete ($remote_ref) -> skipping guard"
    continue
  fi
  TARGET_BRANCH="${remote_ref#refs/heads/}"
  if [ -n "${remote_sha:-}" ] && [ "$remote_sha" != "$ZERO_SHA" ]; then
    GUARD_BASE_REF="$remote_sha" check_branch "$TARGET_BRANCH"
  else
    check_branch "$TARGET_BRANCH"
  fi
done

if [ "$FOUND_REF" -eq 0 ]; then
  BRANCH="$(git rev-parse --abbrev-ref HEAD)"
  check_branch "$BRANCH"
fi
