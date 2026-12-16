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

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
case "$BRANCH" in
  nightly/*)
    echo "[pre-push] Nightly branch ($BRANCH) -> enforcing ci-nightly guard + NIGHTLY_REPORT proof"
    "$PY" scripts/guard.py --mode ci-nightly --verify-proof docs/NIGHTLY_REPORT.md
    ;;
  main|dev)
    echo "[pre-push] Branch ($BRANCH) -> enforcing full dev guard + HANDOFF proof"
    "$PY" scripts/guard.py --mode dev
    "$PY" scripts/guard.py --verify-proof docs/HANDOFF.md
    ;;
  *)
    "$PY" scripts/guard.py --mode dev
    ;;
esac
