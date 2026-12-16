#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# clip-atlas v3.6 VPS Bootstrap (Ubuntu/Debian)
# Installs: git, curl, jq, ffmpeg, Node 22, gh CLI, Python venv + Playwright,
#           Hermes Agent + isolated DeepSeek (Session 1) & GLM (Session 2) profiles
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${1:-$HOME/.clip-atlas-nightly.env}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${SCRIPT_DIR}/env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "[setup-vps] Created env template at ${ENV_FILE}."
  echo "[setup-vps] Fill in REPO_DIR, GH_TOKEN, DEEPSEEK_API_KEY, GLM_API_KEY and re-run."
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

TARGET_REPO="${REPO_DIR:-${REPO_ROOT}}"
SHARED_SKILLS_DIR="${TARGET_REPO}/skills"

# 1. Core system packages + FFmpeg
sudo apt-get update -y
sudo apt-get install -y git curl jq ffmpeg python3 python3-venv python3-pip

# 2. Node.js >= 20 (required by guard.py & cross-lang FNV-1a tests)
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 20 ]]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

# 3. GitHub CLI (gh) & Git HTTPS credential wiring
if ! command -v gh >/dev/null 2>&1; then
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y gh
fi
if [[ -n "${GH_TOKEN:-}" && "${GH_TOKEN}" != ghp_xxxx* ]]; then
  GH_TOKEN="${GH_TOKEN}" gh auth setup-git || true
fi

# 4. Hermes Agent
export PATH="$HOME/.local/bin:$HOME/.hermes/bin:${PATH:-}"
if ! command -v hermes >/dev/null 2>&1; then
  curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
fi

# 5. Python virtualenv + clip-atlas dependencies + Playwright Chromium
if [[ -d "${TARGET_REPO}" ]]; then
  cd "${TARGET_REPO}"
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e ".[web,dev]"
  .venv/bin/playwright install chromium --with-deps
  if [[ -d .git/hooks && -f scripts/pre-push.sh ]]; then
    cp scripts/pre-push.sh .git/hooks/pre-push
    chmod +x .git/hooks/pre-push
  fi
  if [[ -d .git ]]; then
    git config user.name >/dev/null 2>&1 || git config user.name "clip-atlas-nightly"
    git config user.email >/dev/null 2>&1 || git config user.email "nightly@clip-atlas.local"
  fi
fi

# 6. Provision physically isolated Hermes profiles safely via Python (zero YAML/sed injection)
DEEPSEEK_DIR="$HOME/.hermes/profiles/clip-atlas-deepseek"
GLM_DIR="$HOME/.hermes/profiles/clip-atlas-glm"
mkdir -p "${DEEPSEEK_DIR}" "${GLM_DIR}"

python3 - "${SCRIPT_DIR}" "${SHARED_SKILLS_DIR}" "${DEEPSEEK_DIR}" "${GLM_DIR}" <<'PY'
import json
import os
import sys
from pathlib import Path

script_dir = Path(sys.argv[1])
skills_dir = sys.argv[2]
ds_dir = Path(sys.argv[3])
glm_dir = Path(sys.argv[4])

ds_tpl = (script_dir / "profile-deepseek-fixer.config.yaml").read_text(encoding="utf-8")
ds_tpl = ds_tpl.replace('"__SHARED_SKILLS_DIR__"', json.dumps(skills_dir))
if os.environ.get("DEEPSEEK_MODEL"):
    ds_tpl = ds_tpl.replace(
        'default: "deepseek-reasoner"',
        f'default: {json.dumps(os.environ["DEEPSEEK_MODEL"])}',
    )
if os.environ.get("DEEPSEEK_BASE_URL"):
    ds_tpl = ds_tpl.replace(
        'base_url: "https://api.deepseek.com/v1"',
        f'base_url: {json.dumps(os.environ["DEEPSEEK_BASE_URL"])}',
    )
(ds_dir / "config.yaml").write_text(ds_tpl, encoding="utf-8")

glm_tpl = (script_dir / "profile-glm-auditor.config.yaml").read_text(encoding="utf-8")
glm_tpl = glm_tpl.replace('"__SHARED_SKILLS_DIR__"', json.dumps(skills_dir))
glm_model = os.environ.get("GLM_MODEL") or "glm-4.7"
glm_base = (os.environ.get("GLM_BASE_URL") or "").strip()
glm_provider = (os.environ.get("GLM_PROVIDER") or ("custom" if glm_base else "zai")).strip()
if glm_base:
    model_block = (
        f"  provider: {json.dumps(glm_provider)}\n"
        f"  base_url: {json.dumps(glm_base)}\n"
        f"  default: {json.dumps(glm_model)}"
    )
else:
    model_block = (
        f"  provider: {json.dumps(glm_provider)}\n"
        f"  default: {json.dumps(glm_model)}"
    )
glm_tpl = glm_tpl.replace('  provider: "zai"\n  default: "glm-4.7"', model_block)
(glm_dir / "config.yaml").write_text(glm_tpl, encoding="utf-8")
PY

(
  umask 077
  cat > "${DEEPSEEK_DIR}/.env" <<EOF
OPENAI_API_KEY=${DEEPSEEK_API_KEY:-}
DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}
EOF
  cat > "${GLM_DIR}/.env" <<EOF
GLM_API_KEY=${GLM_API_KEY:-}
ZAI_API_KEY=${GLM_API_KEY:-}
ZHIPUAI_API_KEY=${GLM_API_KEY:-}
OPENAI_API_KEY=${GLM_API_KEY:-}
EOF
)
chmod 600 "${DEEPSEEK_DIR}/.env" "${GLM_DIR}/.env"

chmod +x "${SCRIPT_DIR}/run-nightly.sh" "${SCRIPT_DIR}/register-cron.sh"

echo "[setup-vps] Complete!"
echo "  Session 1 (DeepSeek Fixer): ${DEEPSEEK_DIR}/config.yaml"
echo "  Session 2 (GLM Auditor):    ${GLM_DIR}/config.yaml"
echo "  Test with: bash ${SCRIPT_DIR}/run-nightly.sh ${ENV_FILE}"
