#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="pintra-bot"

cd "$APP_DIR"
echo "[*] Pulling latest Pintra Bot changes..."
git pull --ff-only

echo "[*] Updating Python dependencies..."
.venv/bin/pip install -r requirements.txt --progress-bar off

if command -v systemctl >/dev/null 2>&1; then
  echo "[*] Restarting ${SERVICE_NAME}..."
  if [ "$(id -u)" -eq 0 ]; then
    systemctl restart "${SERVICE_NAME}"
    systemctl status "${SERVICE_NAME}" --no-pager -l | head -n 15
  else
    sudo systemctl restart "${SERVICE_NAME}"
    sudo systemctl status "${SERVICE_NAME}" --no-pager -l | head -n 15
  fi
fi
echo "[OK] Update complete."
