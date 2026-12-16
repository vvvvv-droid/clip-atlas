#!/usr/bin/env bash
set -euo pipefail

# Register nightly cron job (default: 02:00 local server time)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAW_ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"
ENV_FILE="$(cd "$(dirname "${RAW_ENV_FILE}")" && pwd)/$(basename "${RAW_ENV_FILE}")"
SCHEDULE="${2:-0 2 * * *}"
LOG_DIR="$HOME/.clip-atlas-logs"
mkdir -p "${LOG_DIR}"

TAG="# clip-atlas-v3-nightly"
CRON_LINE="${SCHEDULE} bash \"${SCRIPT_DIR}/run-nightly.sh\" \"${ENV_FILE}\" >> \"${LOG_DIR}/cron.log\" 2>&1 ${TAG}"

(crontab -l 2>/dev/null | grep -v "${TAG}" || true; echo "${CRON_LINE}") | crontab -
echo "[register-cron] Active schedule:"
crontab -l | grep "${TAG}"
