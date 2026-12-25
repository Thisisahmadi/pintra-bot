#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Pintra Bot — One-Line Bare-Metal Bootstrap Installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Thisisahmadi/pintra-bot/main/install.sh | sudo bash
# ==============================================================================

REPO_URL="${PINTRA_REPO_URL:-https://github.com/Thisisahmadi/pintra-bot.git}"
INSTALL_DIR="${PINTRA_INSTALL_DIR:-/opt/pintra-bot}"

as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo "$@"
  fi
}

echo "================================================================"
echo "  Pintra Bot — One-Line Installer"
echo "  Target: ${INSTALL_DIR}"
echo "================================================================"

if ! command -v git >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    as_root env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::ForceIPv4=true update
    as_root env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::ForceIPv4=true install -y git curl
  else
    echo "[ERROR] git is required. Please install git first."
    exit 1
  fi
fi

if [ -d "${INSTALL_DIR}/.git" ]; then
  echo "[*] Existing installation found — pulling latest changes..."
  as_root git -C "${INSTALL_DIR}" pull --ff-only
else
  echo "[*] Cloning Pintra Bot into ${INSTALL_DIR}..."
  as_root mkdir -p "$(dirname "${INSTALL_DIR}")"
  as_root git clone "${REPO_URL}" "${INSTALL_DIR}"
fi

cd "${INSTALL_DIR}"
chmod +x deploy/install.sh deploy/update.sh

# Re-attach TTY so interactive prompts work when executed via `curl ... | bash`
if [ -t 0 ]; then
  exec bash "${INSTALL_DIR}/deploy/install.sh"
else
  exec bash "${INSTALL_DIR}/deploy/install.sh" < /dev/tty
fi
