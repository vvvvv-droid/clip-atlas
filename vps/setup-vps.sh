#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# clip-atlas v3.0 VPS Bootstrap (Ubuntu/Debian)
# Installs: git, curl, jq, ffmpeg, Node 22, gh CLI, Python venv + Playwright,
#           Hermes Agent + isolated DeepSeek (Session 1) & GLM (Session 2) profiles
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SHARED_SKILLS_DIR="${REPO_ROOT}/skills"
ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${SCRIPT_DIR}/env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "[setup-vps] Created env template at ${ENV_FILE}."
  echo "[setup-vps] Fill in REPO_DIR, GH_TOKEN, DEEPSEEK_API_KEY, GLM_API_KEY and re-run."
  exit 1
fi

# shellcheck disable=SC1090
source "${ENV_FILE}"

# 1. Core system packages + FFmpeg
sudo apt-get update -y
sudo apt-get install -y git curl jq ffmpeg python3 python3-venv python3-pip

# 2. Node.js >= 20 (required by guard.py node --check & cross-lang FNV-1a tests)
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 20 ]]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

# 3. GitHub CLI (gh)
if ! command -v gh >/dev/null 2>&1; then
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y gh
fi

# 4. Hermes Agent
if ! command -v hermes >/dev/null 2>&1; then
  curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
  export PATH="$HOME/.local/bin:$HOME/.hermes/bin:$PATH"
fi

# 5. Python virtualenv + clip-atlas dependencies + Playwright Chromium
TARGET_REPO="${REPO_DIR:-${REPO_ROOT}}"
if [[ -d "${TARGET_REPO}" ]]; then
  cd "${TARGET_REPO}"
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e ".[web,dev]"
  .venv/bin/playwright install chromium --with-deps
fi

# 6. Provision physically isolated Hermes profiles
DEEPSEEK_DIR="$HOME/.hermes/profiles/clip-atlas-deepseek"
GLM_DIR="$HOME/.hermes/profiles/clip-atlas-glm"
mkdir -p "${DEEPSEEK_DIR}" "${GLM_DIR}"

sed "s|__SHARED_SKILLS_DIR__|${SHARED_SKILLS_DIR}|g" "${SCRIPT_DIR}/profile-deepseek-fixer.config.yaml" > "${DEEPSEEK_DIR}/config.yaml"
if [[ -n "${DEEPSEEK_MODEL:-}" ]]; then
  sed -i "s|default: \"deepseek-reasoner\"|default: \"${DEEPSEEK_MODEL}\"|g" "${DEEPSEEK_DIR}/config.yaml"
fi
if [[ -n "${DEEPSEEK_BASE_URL:-}" ]]; then
  sed -i "s|base_url: \"https://api.deepseek.com/v1\"|base_url: \"${DEEPSEEK_BASE_URL}\"|g" "${DEEPSEEK_DIR}/config.yaml"
fi
cat > "${DEEPSEEK_DIR}/.env" <<EOF
OPENAI_API_KEY=${DEEPSEEK_API_KEY:-}
DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}
EOF
chmod 600 "${DEEPSEEK_DIR}/.env"

sed "s|__SHARED_SKILLS_DIR__|${SHARED_SKILLS_DIR}|g" "${SCRIPT_DIR}/profile-glm-auditor.config.yaml" > "${GLM_DIR}/config.yaml"
if [[ -n "${GLM_MODEL:-}" ]]; then
  sed -i "s|default: \"glm-4.7\"|default: \"${GLM_MODEL}\"|g" "${GLM_DIR}/config.yaml"
fi
cat > "${GLM_DIR}/.env" <<EOF
GLM_API_KEY=${GLM_API_KEY:-}
OPENAI_API_KEY=${GLM_API_KEY:-}
EOF
chmod 600 "${GLM_DIR}/.env"

chmod +x "${SCRIPT_DIR}/run-nightly.sh" "${SCRIPT_DIR}/register-cron.sh"

echo "[setup-vps] Complete!"
echo "  Session 1 (DeepSeek Fixer): ${DEEPSEEK_DIR}/config.yaml"
echo "  Session 2 (GLM Auditor):    ${GLM_DIR}/config.yaml"
echo "  Test with: bash ${SCRIPT_DIR}/run-nightly.sh ${ENV_FILE}"
