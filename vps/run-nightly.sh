#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# clip-atlas v3.4 Deterministic Dual-Session Nightly Runner (VPS Hermes)
# Enforces physical context isolation between:
#   - Session 1 (DeepSeek): Bug hunting, TDD regression tests, surgical fixes
#   - Session 2 (GLM):      Strictly read-only audit + cryptographic proof check
# Plus self-healing EXIT trap, circuit-breaker rollback & Draft PR gating.
# =============================================================================

export PATH="$HOME/.local/bin:$HOME/.hermes/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "[nightly] Missing env file: ${ENV_FILE}" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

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

NEED_DEV_RESTORE=0
restore_clean_dev() {
  if [[ "${NEED_DEV_RESTORE}" -eq 1 ]]; then
    echo "[nightly] Self-healing working tree back to clean ${DEV_BRANCH}..."
    git reset --hard >/dev/null 2>&1 || true
    git clean -fd -e .nightly_runtime -e .venv >/dev/null 2>&1 || true
    git checkout -f "${DEV_BRANCH}" >/dev/null 2>&1 || git checkout -f -b "${DEV_BRANCH}" "origin/${DEV_BRANCH}" >/dev/null 2>&1 || true
    git reset --hard "origin/${DEV_BRANCH}" >/dev/null 2>&1 || true
  fi
}
trap restore_clean_dev EXIT

echo "=== [nightly] clip-atlas run ${RUN_TS} ==="

# 1. Cleanliness check & idempotent UTC branch creation
if [[ -n "$(git status --porcelain)" ]]; then
  echo "[nightly] Dirty working tree before start. Aborting."
  send_notification "[clip-atlas Nightly Aborted]" "Working tree on VPS (${REPO_DIR}) was dirty before start."
  exit 1
fi

git_remote() {
  if [[ -n "${GH_TOKEN:-}" ]] && command -v gh >/dev/null 2>&1; then
    GH_TOKEN="${GH_TOKEN}" git -c credential.helper='!gh auth git-credential' "$@"
  else
    git "$@"
  fi
}

git_remote fetch origin "${DEV_BRANCH}"
NEED_DEV_RESTORE=1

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

# 3. Hard Deterministic Guard after Session 1 (outer shell enforces clean rollback)
echo "[nightly] Running hard guard.py --mode nightly after Session 1..."
set +e
"${PY}" scripts/guard.py --mode nightly --json > .nightly_runtime/s1_guard.json
GUARD_RC=$?
set -e

CIRCUIT_TRIPPED=0
if [[ "${GUARD_RC}" -eq 5 ]]; then
  CIRCUIT_TRIPPED=1
  echo "[nightly] CIRCUIT BREAKER OPEN (rc=5) — rolling back src/ & Red Zone to origin/${DEV_BRANCH} while keeping committed tests/!"
  git checkout "origin/${DEV_BRANCH}" -- src/ scripts/ vps/ skills/ .github/ AGENTS.md pyproject.toml .gitattributes .editorconfig .gitignore docs/SPEC.md docs/TASKS.md docs/HANDOFF.md docs/GUARD_AND_SETUP.md || true
  git clean -fd -- src/ scripts/ vps/ skills/ .github/ || true
  git checkout -- tests/ docs/ || true
  git clean -fd -e .nightly_runtime -e .venv || true
  if [[ -n "$(git status --porcelain)" ]]; then
    git commit -m "chore(nightly): circuit-breaker rollback of src/ on ${BRANCH}" || git reset --hard
  fi
elif [[ "${GUARD_RC}" -ne 0 ]]; then
  echo "[nightly] Session 1 guard failed (rc=${GUARD_RC}). Cleaning uncommitted edits."
  git reset --hard HEAD || true
  git clean -fd -e .nightly_runtime -e .venv || true
else
  jq -r '.proof // empty' .nightly_runtime/s1_guard.json > .nightly_runtime/session1_proof.txt
fi

# 4. Session 2: GLM (Zero-Trust Full-Repo Read-Only Auditor; ONLY docs/NIGHTLY_REPORT.md allowed)
echo "[nightly] Starting Session 2 (GLM Independent Read-Only Auditor)..."
repo_non_report_snapshot() {
  {
    git status --porcelain -- . ':!docs/NIGHTLY_REPORT.md'
    git diff HEAD -- . ':!docs/NIGHTLY_REPORT.md'
  } | sha256sum | awk '{print $1}'
}
S2_PRE_SNAPSHOT="$(repo_non_report_snapshot)"
S2_PRE_HEAD="$(git rev-parse HEAD)"

S2_PROMPT="Use the clip-atlas-nightly-auditor skill. You are STRICTLY READ-ONLY on the entire repository EXCEPT docs/NIGHTLY_REPORT.md. Inspect git diff origin/${DEV_BRANCH}, docs/SPEC.md, .nightly_runtime/session1_proof.txt, .nightly_runtime/s1_guard.json, and .nightly_runtime/session1_notes.md. Write docs/NIGHTLY_REPORT.md with exact GUARD_PROOF, all 5 audit items with file:line evidence, and explicit 'VERDICT: APPROVE' or 'VERDICT: REJECT'. Verify with '${PY} scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md'."

timeout "${SESSION2_TIMEOUT_SEC}" hermes --profile clip-atlas-glm chat -q "${S2_PROMPT}" --yolo || {
  echo "[nightly] Session 2 exited non-zero"
}

S2_POST_SNAPSHOT="$(repo_non_report_snapshot)"
S2_POST_HEAD="$(git rev-parse HEAD)"
S2_VIOLATION=0
if [[ "${S2_PRE_SNAPSHOT}" != "${S2_POST_SNAPSHOT}" || "${S2_PRE_HEAD}" != "${S2_POST_HEAD}" ]]; then
  S2_VIOLATION=1
  echo "[nightly] ISOLATION VIOLATION: Session 2 (GLM) modified files outside docs/NIGHTLY_REPORT.md! Reverting."
  git reset --hard "${S2_PRE_HEAD}"
  git clean -fd -e .nightly_runtime -e .venv
fi

# 5. Commit NIGHTLY_REPORT.md (ONLY that file) and run final CI-nightly verification
VERDICT="REJECT"
PR_URL="none"
if [[ "${S2_VIOLATION}" -eq 0 && -f docs/NIGHTLY_REPORT.md ]]; then
  HAS_APPROVE=0
  HAS_REJECT=0
  if grep -Eq '^[[:space:]]*(\*\*|-)?[[:space:]]*VERDICT:[[:space:]]*APPROVE[[:space:]]*(\*\*)?[[:space:]]*$' docs/NIGHTLY_REPORT.md; then
    HAS_APPROVE=1
  fi
  if grep -Eq '^[[:space:]]*(\*\*|-)?[[:space:]]*VERDICT:[[:space:]]*REJECT[[:space:]]*(\*\*)?[[:space:]]*$' docs/NIGHTLY_REPORT.md; then
    HAS_REJECT=1
  fi
  if [[ "${HAS_APPROVE}" -eq 1 && "${HAS_REJECT}" -eq 0 ]]; then
    VERDICT="APPROVE"
  fi
  if [[ -n "$(git status --porcelain -- docs/NIGHTLY_REPORT.md)" ]]; then
    git add docs/NIGHTLY_REPORT.md
    git commit --only docs/NIGHTLY_REPORT.md -m "docs(nightly): independent GLM audit report (${BRANCH})"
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
  git_remote push -u origin "${BRANCH}"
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

SUMMARY="Branch: ${BRANCH}
Session 1 (DeepSeek) Guard RC: ${GUARD_RC} (circuit_breaker=${CIRCUIT_TRIPPED})
Session 2 (GLM) Isolation OK: $([[ ${S2_VIOLATION} -eq 0 ]] && echo YES || echo VIOLATION)
Final Verdict: ${VERDICT}
Draft PR: ${PR_URL}"

send_notification "[clip-atlas Morning Report]" "${SUMMARY}"
