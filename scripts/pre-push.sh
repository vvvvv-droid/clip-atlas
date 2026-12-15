#!/usr/bin/env sh
# Install to .git/hooks/pre-push (chmod +x .git/hooks/pre-push)
if [ -x ".venv/Scripts/python.exe" ]; then
  PY=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
else
  PY="python"
fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "$BRANCH" = "main" ]; then
  echo "[pre-push] Direct push to main blocked unless running full dev guard..."
fi

"$PY" scripts/guard.py --mode dev
