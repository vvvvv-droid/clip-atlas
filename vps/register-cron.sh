#!/usr/bin/env bash
set -euo pipefail

# Register nightly cron job (default: 02:00 local server time, slot1)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAW_ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"
ENV_FILE="$(cd "$(dirname "${RAW_ENV_FILE}")" && pwd)/$(basename "${RAW_ENV_FILE}")"
SCHEDULE="${2:-0 2 * * *}"
SLOT="${3:-slot1}"
if [[ ! "${SLOT}" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "[register-cron] Invalid slot name '${SLOT}' (allowed: ^[A-Za-z0-9_-]+$)" >&2
  exit 1
fi
LOG_DIR="$HOME/.clip-atlas-logs"
mkdir -p "${LOG_DIR}"

TAG="# clip-atlas-v3-nightly:${SLOT}"
CRON_LINE="${SCHEDULE} bash \"${SCRIPT_DIR}/run-nightly.sh\" \"${ENV_FILE}\" > \"${LOG_DIR}/cron-last-${SLOT}.log\" 2>&1 ${TAG}"

if [[ "${SLOT}" == "slot1" ]]; then
  FILTER_RE="# clip-atlas-v3-nightly(:${SLOT})?[[:space:]]*$"
else
  FILTER_RE="# clip-atlas-v3-nightly:${SLOT}[[:space:]]*$"
fi

(crontab -l 2>/dev/null | grep -Ev "${FILTER_RE}" || true; echo "${CRON_LINE}") | crontab -
echo "[register-cron] Active schedule (${SLOT}):"
crontab -l | grep -E "# clip-atlas-v3-nightly:${SLOT}[[:space:]]*$"
