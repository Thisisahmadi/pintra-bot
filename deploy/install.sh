#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Pintra Bot — Native Bare-Metal Resumable Installer (NO Docker)
# Python venv + systemd + Manual Port + SSL without Port 80/443 (ArvanCloud Ready)
# ==============================================================================

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="pintra-bot"
STATE_FILE="$APP_DIR/.install_state"

as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo "$@"
  fi
}

echo "================================================================"
echo "  Pintra Bot — Native Bare-Metal Installer"
echo "  No Docker | Manual Port | ArvanCloud & Let's Encrypt DNS-01 SSL"
echo "================================================================"
echo ""

# 1. Ensure Python 3, venv, openssl
if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "[*] Installing python3, python3-venv, openssl..."
    as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o Acquire::ForceIPv4=true update
    as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o Acquire::ForceIPv4=true install -y python3 python3-venv python3-pip openssl
  else
    echo "[ERROR] python3 not found. Please install python3, python3-venv, and openssl first."
    exit 1
  fi
fi

PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
echo "[OK] Python $PY_VER detected."

# 2. Virtual environment & dependencies
cd "$APP_DIR"
if [ -x ".venv/bin/python" ] && .venv/bin/python -c "import fastapi, uvicorn, aiogram, sqlalchemy, httpx, apscheduler, jdatetime, qrcode" >/dev/null 2>&1; then
  echo "[OK] Python virtual environment and dependencies already installed (skipping)."
else
  echo "[*] Creating virtual environment and installing dependencies..."
  if [ -d ".venv" ] && [ ! -x ".venv/bin/pip" ]; then
    rm -rf .venv
  fi
  if [ ! -d ".venv" ]; then
    if ! python3 -m venv .venv 2>/dev/null; then
      rm -rf .venv
      python3 -m venv --without-pip .venv
      curl -sSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
    fi
  fi
  .venv/bin/pip install --upgrade pip --progress-bar off
  .venv/bin/pip install -r requirements.txt --progress-bar off
  echo "[OK] Dependencies installed."
fi

# Helper: read existing .env key if present
env_get() {
  local key="$1"
  if [ -f "$APP_DIR/.env" ]; then
    grep -E "^${key}=" "$APP_DIR/.env" | head -n1 | cut -d= -f2- || true
  fi
}

# 3. Choose manual free port (avoid conflict with existing services)
port_in_use_by_other() {
  local p="$1"
  local existing_port
  existing_port=$(env_get "APP_PORT")
  if [ "$p" = "$existing_port" ] && command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    return 1
  fi
  if command -v ss >/dev/null 2>&1; then
    ss -tln | awk '{print $4}' | grep -Eq "(:|\\])${p}$"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"$p" -sTCP:LISTEN -P -n >/dev/null 2>&1
  else
    return 1
  fi
}

pick_random_free_port() {
  for _ in $(seq 1 30); do
    local candidate
    candidate=$(shuf -i 15000-55000 -n 1 2>/dev/null || python3 -c "import random; print(random.randint(15000, 55000))")
    if ! port_in_use_by_other "$candidate"; then
      echo "$candidate"
      return 0
    fi
  done
  echo "28745"
}

APP_PORT=$(env_get "APP_PORT")
if [ -z "$APP_PORT" ]; then
  APP_PORT=$(pick_random_free_port)
fi
echo ""
echo "[*] Choose any free port (e.g. 443, 8080, 8443, or the auto-picked random port)."
while true; do
  read -r -p "Panel & callback port [auto-picked free port: ${APP_PORT}]: " INPUT_PORT
  APP_PORT="${INPUT_PORT:-$APP_PORT}"
  if ! [[ "$APP_PORT" =~ ^[0-9]+$ ]] || [ "$APP_PORT" -lt 1 ] || [ "$APP_PORT" -gt 65535 ]; then
    echo "[WARN] Enter a valid port between 1 and 65535."
    APP_PORT=$(pick_random_free_port)
    continue
  fi
  if port_in_use_by_other "$APP_PORT"; then
    echo "[WARN] Port ${APP_PORT} is already in use by another process! Choose a free port."
    APP_PORT=$(pick_random_free_port)
    continue
  fi
  echo "[OK] Port ${APP_PORT} is free and available."
  break
done

# 4. Admin Panel credentials & secret randomized path
ADMIN_PATH=$(env_get "ADMIN_PATH")
if [ -z "$ADMIN_PATH" ]; then
  ADMIN_PATH="/panel-$(openssl rand -hex 4)"
fi
read -r -p "Secret Admin URL path [default: ${ADMIN_PATH}]: " INPUT_APATH
ADMIN_PATH="${INPUT_APATH:-$ADMIN_PATH}"

ADMIN_USERNAME=$(env_get "ADMIN_USERNAME")
ADMIN_USERNAME="${ADMIN_USERNAME:-admin}"
read -r -p "Admin username [default: ${ADMIN_USERNAME}]: " INPUT_USER
ADMIN_USERNAME="${INPUT_USER:-$ADMIN_USERNAME}"

ADMIN_PASSWORD_HASH=$(env_get "ADMIN_PASSWORD_HASH")
if [ -n "$ADMIN_PASSWORD_HASH" ]; then
  read -r -s -p "Admin password [press Enter to keep existing]: " INPUT_PASS
  echo ""
else
  while true; do
    read -r -s -p "Admin password (min 8 chars): " INPUT_PASS
    echo ""
    if [ "${#INPUT_PASS}" -ge 8 ]; then
      break
    fi
    echo "[WARN] Password must be at least 8 characters."
  done
fi

if [ -n "${INPUT_PASS:-}" ]; then
  ADMIN_PASSWORD_HASH=$(.venv/bin/python -c "import sys; from app.utils import hash_password; print(hash_password(sys.argv[1]))" "$INPUT_PASS")
fi

SESSION_SECRET=$(env_get "SESSION_SECRET")
if [ -z "$SESSION_SECRET" ] || [ "$SESSION_SECRET" = "change-me-to-a-long-random-secret" ]; then
  SESSION_SECRET=$(openssl rand -hex 32)
fi

WEBHOOK_SECRET=$(env_get "WEBHOOK_SECRET")
if [ -z "$WEBHOOK_SECRET" ] || [ "$WEBHOOK_SECRET" = "change-me-to-a-random-webhook-secret" ]; then
  WEBHOOK_SECRET=$(openssl rand -hex 24)
fi

# 5. SSL Setup (works behind ArvanCloud without port 80/443)
APP_HOST="0.0.0.0"
SSL_CERTFILE=$(env_get "SSL_CERTFILE")
SSL_KEYFILE=$(env_get "SSL_KEYFILE")
COOKIE_SECURE="false"
SCHEME="http"
DISPLAY_HOST=""

echo ""
echo "=== SSL Configuration (ArvanCloud / Direct HTTPS) ==="
echo "  1) Let's Encrypt DNS-01 (Certbot — NO port 80/443 needed, ideal behind ArvanCloud)"
echo "  2) Existing certificate paths (ArvanCloud Origin SSL / custom PEM)"
echo "  3) Generate Self-Signed SSL certificate (OpenSSL)"
echo "  4) Generate Nginx SSL reverse-proxy config (bind app to 127.0.0.1)"
echo "  5) HTTP only (no SSL)"
while true; do
  read -r -p "Choose SSL mode [1-5, default: 1]: " SSL_MODE
  SSL_MODE="${SSL_MODE:-1}"
  case "$SSL_MODE" in
    1)
      read -r -p "Domain name behind ArvanCloud (e.g. bot.yourdomain.com): " LE_DOMAIN
      if [ -z "$LE_DOMAIN" ]; then continue; fi
      read -r -p "Email for Let's Encrypt notices: " LE_EMAIL
      if [ -z "$LE_EMAIL" ]; then continue; fi
      if ! command -v certbot >/dev/null 2>&1; then
        as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o Acquire::ForceIPv4=true update
        as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o Acquire::ForceIPv4=true install -y certbot
      fi
      echo ""
      echo "[*] Add the TXT record shown below in ArvanCloud DNS, wait ~20s, then press Enter."
      if ! as_root certbot certonly --manual --preferred-challenges dns \
        -d "${LE_DOMAIN}" --agree-tos -m "${LE_EMAIL}" --no-eff-email; then
        echo "[WARN] Certbot DNS-01 failed. Returning to SSL menu..."
        continue
      fi
      SSL_CERTFILE="/etc/letsencrypt/live/${LE_DOMAIN}/fullchain.pem"
      SSL_KEYFILE="/etc/letsencrypt/live/${LE_DOMAIN}/privkey.pem"
      COOKIE_SECURE="true"
      SCHEME="https"
      DISPLAY_HOST="$LE_DOMAIN"
      break
      ;;
    2)
      read -r -p "Full path to fullchain.pem: " SSL_CERTFILE
      read -r -p "Full path to privkey.pem: " SSL_KEYFILE
      if [ ! -f "$SSL_CERTFILE" ] || [ ! -f "$SSL_KEYFILE" ]; then
        echo "[WARN] Certificate files not found."
        continue
      fi
      read -r -p "Public domain name (e.g. bot.yourdomain.com): " DISPLAY_HOST
      COOKIE_SECURE="true"
      SCHEME="https"
      break
      ;;
    3)
      mkdir -p "$APP_DIR/certs"
      read -r -p "Domain or Hostname for CN [default: localhost]: " CERT_CN
      CERT_CN="${CERT_CN:-localhost}"
      SSL_CERTFILE="$APP_DIR/certs/fullchain.pem"
      SSL_KEYFILE="$APP_DIR/certs/privkey.pem"
      openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$SSL_KEYFILE" -out "$SSL_CERTFILE" \
        -days 825 -subj "/CN=${CERT_CN}" >/dev/null 2>&1
      chmod 600 "$SSL_KEYFILE"
      COOKIE_SECURE="true"
      SCHEME="https"
      DISPLAY_HOST="$CERT_CN"
      break
      ;;
    4)
      APP_HOST="127.0.0.1"
      COOKIE_SECURE="true"
      SCHEME="https"
      read -r -p "Domain behind ArvanCloud (e.g. bot.yourdomain.com): " NGINX_DOMAIN
      if [ -z "$NGINX_DOMAIN" ]; then continue; fi
      read -r -p "External Nginx HTTPS port [default: 8443]: " NGINX_PORT
      NGINX_PORT="${NGINX_PORT:-8443}"
      sed \
        -e "s|__DOMAIN__|${NGINX_DOMAIN}|g" \
        -e "s|__EXT_PORT__|${NGINX_PORT}|g" \
        -e "s|__APP_PORT__|${APP_PORT}|g" \
        "$APP_DIR/deploy/nginx-ssl.conf.tpl" > "$APP_DIR/deploy/nginx-ssl.conf"
      DISPLAY_HOST="${NGINX_DOMAIN}"
      echo "[OK] Nginx config generated at $APP_DIR/deploy/nginx-ssl.conf"
      break
      ;;
    5)
      SSL_CERTFILE=""
      SSL_KEYFILE=""
      SCHEME="http"
      break
      ;;
    *)
      echo "[WARN] Invalid option."
      ;;
  esac
done

DEFAULT_PUBLIC_URL=$(env_get "PUBLIC_BASE_URL")
if [ -z "$DEFAULT_PUBLIC_URL" ]; then
  if [ -n "$DISPLAY_HOST" ]; then
    DEFAULT_PUBLIC_URL="${SCHEME}://${DISPLAY_HOST}:${APP_PORT}"
  else
    DEFAULT_PUBLIC_URL="${SCHEME}://127.0.0.1:${APP_PORT}"
  fi
fi
read -r -p "Public Base URL behind ArvanCloud (used for NovinoPay callback) [default: ${DEFAULT_PUBLIC_URL}]: " INPUT_PUB
PUBLIC_BASE_URL="${INPUT_PUB:-$DEFAULT_PUBLIC_URL}"

# 6. Telegram, PasarGuard (Germany), and NovinoPay credentials
echo ""
echo "=== Telegram, PasarGuard (Germany), & NovinoPay Settings ==="
echo "(Press Enter to keep existing value or leave blank to edit .env later)"

BOT_TOKEN=$(env_get "BOT_TOKEN")
read -r -p "Telegram Bot Token [keep existing if blank]: " IN_BOT
BOT_TOKEN="${IN_BOT:-$BOT_TOKEN}"

ADMIN_TELEGRAM_IDS=$(env_get "ADMIN_TELEGRAM_IDS")
read -r -p "Admin Telegram numeric ID(s) comma-separated [${ADMIN_TELEGRAM_IDS}]: " IN_ADM
ADMIN_TELEGRAM_IDS="${IN_ADM:-$ADMIN_TELEGRAM_IDS}"

BACKUP_CHAT_ID=$(env_get "BACKUP_CHAT_ID")
read -r -p "Backup Telegram Chat/Channel ID [${BACKUP_CHAT_ID:-$ADMIN_TELEGRAM_IDS}]: " IN_BKP
BACKUP_CHAT_ID="${IN_BKP:-${BACKUP_CHAT_ID:-$ADMIN_TELEGRAM_IDS}}"

PASARGUARD_URL=$(env_get "PASARGUARD_URL")
read -r -p "PasarGuard Panel URL (Germany, e.g. https://panel.example.com) [${PASARGUARD_URL}]: " IN_PGURL
PASARGUARD_URL="${IN_PGURL:-$PASARGUARD_URL}"

PASARGUARD_USERNAME=$(env_get "PASARGUARD_USERNAME")
read -r -p "PasarGuard Admin Username [${PASARGUARD_USERNAME}]: " IN_PGUSER
PASARGUARD_USERNAME="${IN_PGUSER:-$PASARGUARD_USERNAME}"

PASARGUARD_PASSWORD=$(env_get "PASARGUARD_PASSWORD")
read -r -s -p "PasarGuard Admin Password [keep existing if blank]: " IN_PGPASS
echo ""
PASARGUARD_PASSWORD="${IN_PGPASS:-$PASARGUARD_PASSWORD}"

PASARGUARD_API_KEY=$(env_get "PASARGUARD_API_KEY")
read -r -s -p "PasarGuard API Key (optional, leave blank to use user/pass) [keep existing if blank]: " IN_PGKEY
echo ""
PASARGUARD_API_KEY="${IN_PGKEY:-$PASARGUARD_API_KEY}"

NOVINOPAY_MERCHANT_ID=$(env_get "NOVINOPAY_MERCHANT_ID")
read -r -p "NovinoPay Merchant ID [${NOVINOPAY_MERCHANT_ID}]: " IN_NOVM
NOVINOPAY_MERCHANT_ID="${IN_NOVM:-$NOVINOPAY_MERCHANT_ID}"

NOVINOPAY_PROXY_URL=$(env_get "NOVINOPAY_PROXY_URL")
read -r -p "NovinoPay SOCKS5 Proxy URL (socks5://user:pass@ip:port) [keep existing if blank]: " IN_NOVP
NOVINOPAY_PROXY_URL="${IN_NOVP:-$NOVINOPAY_PROXY_URL}"

NOVINOPAY_CALLBACK_URL=$(env_get "NOVINOPAY_CALLBACK_URL")
read -r -p "NovinoPay Callback Relay URL (optional) [${NOVINOPAY_CALLBACK_URL}]: " IN_NOVC
NOVINOPAY_CALLBACK_URL="${IN_NOVC:-$NOVINOPAY_CALLBACK_URL}"

IPPANEL_API_KEY=$(env_get "IPPANEL_API_KEY")
IPPANEL_FROM_NUMBER=$(env_get "IPPANEL_FROM_NUMBER")
IPPANEL_FROM_NUMBER="${IPPANEL_FROM_NUMBER:-+983000505}"
IPPANEL_PATTERN_CODE=$(env_get "IPPANEL_PATTERN_CODE")
IPPANEL_PARAM_NAME=$(env_get "IPPANEL_PARAM_NAME")
IPPANEL_PARAM_NAME="${IPPANEL_PARAM_NAME:-code}"

# 7. Write .env with strict 600 permissions
if [ -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env" "$APP_DIR/.env.bak.$(date +%Y%m%d%H%M%S)"
fi

cat > "$APP_DIR/.env" <<EOF
APP_HOST=${APP_HOST}
APP_PORT=${APP_PORT}
PUBLIC_BASE_URL=${PUBLIC_BASE_URL}
SSL_CERTFILE=${SSL_CERTFILE}
SSL_KEYFILE=${SSL_KEYFILE}
COOKIE_SECURE=${COOKIE_SECURE}
ADMIN_PATH=${ADMIN_PATH}

ADMIN_USERNAME=${ADMIN_USERNAME}
ADMIN_PASSWORD=
ADMIN_PASSWORD_HASH=${ADMIN_PASSWORD_HASH}
SESSION_SECRET=${SESSION_SECRET}
WEBHOOK_SECRET=${WEBHOOK_SECRET}

DATABASE_URL=sqlite+aiosqlite:///./data/pintra.db

BOT_TOKEN=${BOT_TOKEN}
ADMIN_TELEGRAM_IDS=${ADMIN_TELEGRAM_IDS}
BACKUP_CHAT_ID=${BACKUP_CHAT_ID}

PASARGUARD_URL=${PASARGUARD_URL}
PASARGUARD_USERNAME=${PASARGUARD_USERNAME}
PASARGUARD_PASSWORD=${PASARGUARD_PASSWORD}
PASARGUARD_API_KEY=${PASARGUARD_API_KEY}
PASARGUARD_VERIFY_SSL=true

NOVINOPAY_MERCHANT_ID=${NOVINOPAY_MERCHANT_ID}
NOVINOPAY_PROXY_URL=${NOVINOPAY_PROXY_URL}
NOVINOPAY_CALLBACK_URL=${NOVINOPAY_CALLBACK_URL}
NOVINOPAY_REQUEST_URL=https://api.novinopay.com/payment/ipg/v2/request
NOVINOPAY_VERIFY_URL=https://api.novinopay.com/payment/ipg/v2/verification

IPPANEL_API_KEY=${IPPANEL_API_KEY}
IPPANEL_FROM_NUMBER=${IPPANEL_FROM_NUMBER}
IPPANEL_PATTERN_CODE=${IPPANEL_PATTERN_CODE}
IPPANEL_PARAM_NAME=${IPPANEL_PARAM_NAME}

MONITOR_INTERVAL_SECONDS=60
BACKUP_ENABLED=true
BACKUP_HOUR=3
BACKUP_MINUTE=0
TIMEZONE=Asia/Tehran
EOF
chmod 600 "$APP_DIR/.env"
mkdir -p "$APP_DIR/data/backups"
rm -f "$STATE_FILE"
echo "[OK] .env written with 600 permissions."

# 8. Install & start systemd service on Linux
if [[ "$(uname -s)" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
  RUN_USER="${SUDO_USER:-$(whoami)}"
  SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

  echo ""
  echo "[*] Installing & starting systemd service (${SERVICE_NAME})..."
  sed \
    -e "s|__APP_DIR__|${APP_DIR}|g" \
    -e "s|__RUN_USER__|${RUN_USER}|g" \
    "$APP_DIR/deploy/pintra-bot.service.tpl" | as_root tee "$SERVICE_FILE" >/dev/null

  as_root systemctl daemon-reload
  as_root systemctl enable "${SERVICE_NAME}"
  as_root systemctl restart "${SERVICE_NAME}"
  echo "[OK] Service ${SERVICE_NAME} is active and running."

  # Install global `pintrabot` CLI command
  sed "s|__APP_DIR__|${APP_DIR}|g" "$APP_DIR/deploy/pintrabot-bin.tpl" | as_root tee /usr/local/bin/pintrabot >/dev/null
  as_root chmod +x /usr/local/bin/pintrabot
  echo "[OK] CLI installed! Run 'pintrabot' from anywhere in your terminal."

  if [ "$APP_HOST" = "0.0.0.0" ] && command -v ufw >/dev/null 2>&1; then
    read -r -p "Open port ${APP_PORT}/tcp in UFW firewall? [y/N]: " OPEN_UFW
    if [[ "${OPEN_UFW,,}" == "y" ]]; then
      as_root ufw allow "${APP_PORT}/tcp"
      echo "[OK] Port ${APP_PORT}/tcp opened in UFW."
    fi
  fi

  echo ""
  echo "================================================================"
  echo "  Pintra Bot Installation Complete!"
  echo "  Admin Panel : ${PUBLIC_BASE_URL}${ADMIN_PATH}"
  echo "  Callback URL: ${PUBLIC_BASE_URL}/pay/callback"
  echo "  Username    : ${ADMIN_USERNAME}"
  echo ""
  echo "  Useful systemd commands:"
  echo "    systemctl status ${SERVICE_NAME}"
  echo "    journalctl -u ${SERVICE_NAME} -f"
  echo "    systemctl restart ${SERVICE_NAME}"
  echo "    bash ${APP_DIR}/deploy/update.sh"
  echo "================================================================"
else
  echo ""
  echo "[OK] Local setup ready! Run: cd ${APP_DIR} && .venv/bin/python run.py"
fi
