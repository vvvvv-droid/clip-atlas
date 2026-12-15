#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# clip-atlas v3.0 Deterministic Dual-Session Nightly Runner (VPS Hermes)
# Enforces physical context isolation between:
#   - Session 1 (DeepSeek): Bug hunting, TDD regression tests, surgical fixes
#   - Session 2 (GLM):      Strictly read-only audit + cryptographic proof check
# Plus hard outer-shell rollback on 3-strike circuit breaker & Draft PR gating.
# =============================================================================

export PATH="$HOME/.local/bin:$HOME/.hermes/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "[nightly] Missing env file: ${ENV_FILE}" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "${ENV_FILE}"

: "${REPO_DIR:?REPO_DIR must be set in ${ENV_FILE}}"
DEV_BRANCH="${DEV_BRANCH:-dev}"
SESSION1_TIMEOUT_SEC="${SESSION1_TIMEOUT_SEC:-1800}"
SESSION2_TIMEOUT_SEC="${SESSION2_TIMEOUT_SEC:-900}"

LOCK_FILE="/tmp/clip-atlas-nightly.lock"
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "[nightly] Another nightly run is active. Skipping."
  exit 0
fi

cd "${REPO_DIR}"
PY=".venv/bin/python"
if [[ ! -x "${PY}" ]]; then
  PY="python3"
fi

mkdir -p .nightly_runtime
UTC_DAY="$(date -u +%Y%m%d)"
RUN_TS="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_FILE=".nightly_runtime/run-${RUN_TS}.log"
exec > >(tee -a "${LOG_FILE}") 2>&1

send_notification() {
  local title="$1"
  local body="$2"
  local msg="${title}"$'\n\n'"${body}"

  if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
    curl -fsSL -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
      --data-urlencode "text=${msg:0:3900}" >/dev/null || echo "[notify] Telegram failed"
  fi
  if [[ -n "${WEBHOOK_URL:-}" ]]; then
    local fmt="${WEBHOOK_FORMAT:-feishu}"
    local payload
    if [[ "${fmt}" == "discord" ]]; then
      payload="$(jq -n --arg c "${msg:0:1900}" '{content: $c}')"
    elif [[ "${fmt}" == "slack" ]]; then
      payload="$(jq -n --arg t "${msg:0:3000}" '{text: $t}')"
    else
      payload="$(jq -n --arg t "${msg:0:3500}" '{msg_type: "text", content: {text: $t}}')"
    fi
    curl -fsSL -X POST -H "Content-Type: application/json" -d "${payload}" "${WEBHOOK_URL}" >/dev/null || echo "[notify] Webhook failed"
  fi
}

echo "=== [nightly] clip-atlas run ${RUN_TS} ==="

# 1. Cleanliness check & idempotent UTC branch creation
if [[ -n "$(git status --porcelain)" ]]; then
  echo "[nightly] Dirty working tree before start. Aborting."
  send_notification "[clip-atlas Nightly Aborted]" "Working tree on VPS (${REPO_DIR}) was dirty before start."
  exit 1
fi

git fetch origin "${DEV_BRANCH}"
BRANCH="nightly/${UTC_DAY}"
REV=2
while git show-ref --verify --quiet "refs/heads/${BRANCH}" || git show-ref --verify --quiet "refs/remotes/origin/${BRANCH}"; do
  BRANCH="nightly/${UTC_DAY}-r${REV}"
  REV=$((REV + 1))
done

git checkout -b "${BRANCH}" "origin/${DEV_BRANCH}"
echo "[nightly] Created isolated branch: ${BRANCH} from origin/${DEV_BRANCH}"

# 2. Session 1: DeepSeek (Fixer + TDD regression tests)
echo "[nightly] Starting Session 1 (DeepSeek Fixer)..."
S1_PROMPT="Use the clip-atlas-nightly-fixer skill. Perform cold start (AGENTS.md, docs/SPEC.md, docs/HANDOFF.md, docs/DEFECT_LEDGER.md), run the 5 mandatory boundary audits, fix real bugs via TDD (<=150 yellow-zone lines, never touch Red Zone), add at least 2 meaningful boundary regression tests, commit cleanly on ${BRANCH}, run '${PY} scripts/guard.py --mode nightly --json', and save the GUARD_PROOF line to .nightly_runtime/session1_proof.txt and audit notes to .nightly_runtime/session1_notes.md."

timeout "${SESSION1_TIMEOUT_SEC}" hermes --profile clip-atlas-deepseek chat -q "${S1_PROMPT}" --yolo || {
  echo "[nightly] Session 1 exited non-zero"
}

# 3. Hard Deterministic Guard after Session 1 (outer shell enforces rollback on circuit breaker)
echo "[nightly] Running hard guard.py --mode nightly after Session 1..."
set +e
"${PY}" scripts/guard.py --mode nightly --json > .nightly_runtime/s1_guard.json
GUARD_RC=$?
set -e

CIRCUIT_TRIPPED=0
if [[ "${GUARD_RC}" -eq 5 ]]; then
  CIRCUIT_TRIPPED=1
  echo "[nightly] CIRCUIT BREAKER OPEN (rc=5) — outer runner rolling back src/ while keeping tests/!"
  git checkout "origin/${DEV_BRANCH}" -- src/ || true
elif [[ "${GUARD_RC}" -ne 0 ]]; then
  echo "[nightly] Session 1 guard failed (rc=${GUARD_RC}). Rolling back uncommitted src/ edits."
  git checkout -- src/ || true
else
  jq -r '.proof // empty' .nightly_runtime/s1_guard.json > .nightly_runtime/session1_proof.txt
fi

# 4. Session 2: GLM (Physically Isolated Read-Only Auditor)
echo "[nightly] Starting Session 2 (GLM Independent Read-Only Auditor)..."
S2_WATCH_PATHS=(src/ tests/ scripts/ vps/ skills/)
S2_PRE_SNAPSHOT="$({ git status --porcelain -- "${S2_WATCH_PATHS[@]}"; git diff -- "${S2_WATCH_PATHS[@]}"; } | sha256sum | awk '{print $1}')"
S2_PRE_HEAD="$(git rev-parse HEAD)"

S2_PROMPT="Use the clip-atlas-nightly-auditor skill. You are STRICTLY READ-ONLY on src/ and tests/. Inspect git diff origin/${DEV_BRANCH}, docs/SPEC.md, .nightly_runtime/session1_proof.txt, .nightly_runtime/s1_guard.json, and .nightly_runtime/session1_notes.md. Write docs/NIGHTLY_REPORT.md with exact GUARD_PROOF, all 5 audit items with file:line evidence, and explicit 'VERDICT: APPROVE' or 'VERDICT: REJECT'. Verify with '${PY} scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md'."

timeout "${SESSION2_TIMEOUT_SEC}" hermes --profile clip-atlas-glm chat -q "${S2_PROMPT}" --yolo || {
  echo "[nightly] Session 2 exited non-zero"
}

# Mechanically verify Session 2 did NOT touch tracked or untracked files under watched paths
S2_POST_SNAPSHOT="$({ git status --porcelain -- "${S2_WATCH_PATHS[@]}"; git diff -- "${S2_WATCH_PATHS[@]}"; } | sha256sum | awk '{print $1}')"
S2_POST_HEAD="$(git rev-parse HEAD)"
S2_VIOLATION=0
if [[ "${S2_PRE_SNAPSHOT}" != "${S2_POST_SNAPSHOT}" || "${S2_PRE_HEAD}" != "${S2_POST_HEAD}" ]]; then
  S2_VIOLATION=1
  echo "[nightly] ISOLATION VIOLATION: Session 2 (GLM) attempted to modify code/commits! Reverting."
  git reset --hard "${S2_PRE_HEAD}"
  git clean -fd -- "${S2_WATCH_PATHS[@]}"
fi

# 5. Commit NIGHTLY_REPORT.md (if present) and run final CI-nightly verification
VERDICT="REJECT"
PR_URL="none"
if [[ "${S2_VIOLATION}" -eq 0 && -f docs/NIGHTLY_REPORT.md ]]; then
  if grep -q "VERDICT: APPROVE" docs/NIGHTLY_REPORT.md; then
    VERDICT="APPROVE"
  fi
  if [[ -n "$(git status --porcelain -- docs/NIGHTLY_REPORT.md)" ]]; then
    git add docs/NIGHTLY_REPORT.md
    git commit -m "docs(nightly): independent GLM audit report (${BRANCH})"
  fi
fi

FINAL_GUARD_OK=0
if [[ "${GUARD_RC}" -eq 0 && "${S2_VIOLATION}" -eq 0 && "${VERDICT}" == "APPROVE" ]]; then
  if "${PY}" scripts/guard.py --mode ci-nightly --verify-proof docs/NIGHTLY_REPORT.md; then
    FINAL_GUARD_OK=1
  else
    VERDICT="REJECT"
  fi
fi

# 6. Push branch & open Draft PR ONLY if fully approved and verified
if [[ "${FINAL_GUARD_OK}" -eq 1 ]]; then
  git push -u origin "${BRANCH}"
  PR_URL="$(GH_TOKEN="${GH_TOKEN:-}" gh pr create \
    --draft \
    --base "${DEV_BRANCH}" \
    --head "${BRANCH}" \
    --title "[Nightly ${UTC_DAY}] Verified audit & fixes (${BRANCH})" \
    --body-file docs/NIGHTLY_REPORT.md)"
  echo "[nightly] Draft PR opened: ${PR_URL}"
else
  echo "[nightly] Blocking PR creation (guard_rc=${GUARD_RC}, circuit=${CIRCUIT_TRIPPED}, s2_violation=${S2_VIOLATION}, verdict=${VERDICT})."
fi

# Return to clean dev branch for next run
git checkout "${DEV_BRANCH}" 2>/dev/null || git checkout -b "${DEV_BRANCH}" "origin/${DEV_BRANCH}"

SUMMARY="Branch: ${BRANCH}
Session 1 (DeepSeek) Guard RC: ${GUARD_RC} (circuit_breaker=${CIRCUIT_TRIPPED})
Session 2 (GLM) Isolation OK: $([[ ${S2_VIOLATION} -eq 0 ]] && echo YES || echo VIOLATION)
Final Verdict: ${VERDICT}
Draft PR: ${PR_URL}"

send_notification "[clip-atlas Morning Report]" "${SUMMARY}"
echo "=== [nightly] Completed at $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
