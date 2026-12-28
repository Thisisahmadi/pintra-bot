#!/usr/bin/env python3
from __future__ import annotations

import getpass
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

# Ensure project root is importable
APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from app.utils import hash_password  # noqa: E402

ENV_FILE = APP_DIR / ".env"
SERVICE_NAME = "pintra-bot"

# ANSI Colors
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_CYAN = "\033[96m"
C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"
C_RED = "\033[91m"
C_DIM = "\033[90m"


def read_env(env_path: Path = ENV_FILE) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not env_path.exists():
        return data
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def update_env_values(updates: Dict[str, str], env_path: Path = ENV_FILE) -> None:
    """Safely updates or appends keys in .env while preserving comments and other keys."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    seen: set[str] = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


def _run(cmd: list[str], check: bool = False) -> int:
    try:
        res = subprocess.run(cmd, check=check)
        return res.returncode
    except FileNotFoundError:
        print(f"{C_RED}[ERROR] Command not found: {cmd[0]}{C_RESET}")
        return 127
    except KeyboardInterrupt:
        return 0


def _systemctl(action: str) -> None:
    if sys.platform != "linux":
        print(f"{C_YELLOW}[INFO] systemctl is only available on Linux servers.{C_RESET}")
        return
    cmd = ["systemctl", action, SERVICE_NAME]
    if os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    rc = _run(cmd)
    if rc == 0:
        print(f"{C_GREEN}[OK] systemctl {action} {SERVICE_NAME} succeeded.{C_RESET}")


def _is_port_free(port: int, current_port: Optional[int] = None) -> bool:
    if current_port is not None and port == current_port:
        return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _resolve_db_path(env: Dict[str, str]) -> Path:
    raw_url = env.get("DATABASE_URL", "sqlite+aiosqlite:///./data/pintra.db")
    for pfx in ("sqlite+aiosqlite:///", "sqlite:///"):
        if raw_url.startswith(pfx):
            rel = raw_url[len(pfx):]
            p = Path(rel)
            return p if p.is_absolute() else (APP_DIR / p).resolve()
    return (APP_DIR / "data" / "pintra.db").resolve()


def _get_db_stats(env: Dict[str, str]) -> Dict[str, int]:
    db_path = _resolve_db_path(env)
    stats = {"customers": 0, "accounts": 0, "orders": 0, "revenue": 0}
    if not db_path.exists():
        return stats
    try:
        conn = sqlite3.connect(str(db_path))
        cur = conn.cursor()
        stats["customers"] = int(cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0])
        stats["accounts"] = int(cur.execute("SELECT COUNT(*) FROM vpn_accounts").fetchone()[0])
        stats["orders"] = int(
            cur.execute("SELECT COUNT(*) FROM orders WHERE status IN ('paid','provisioned')").fetchone()[0]
        )
        stats["revenue"] = int(
            cur.execute("SELECT COALESCE(SUM(total_tomans), 0) FROM orders WHERE status IN ('paid','provisioned')").fetchone()[0]
        )
        conn.close()
    except Exception:
        pass
    return stats


def action_status() -> None:
    env = read_env()
    stats = _get_db_stats(env)
    pub = env.get("PUBLIC_BASE_URL", "—").rstrip("/")
    apath = env.get("ADMIN_PATH", "/admin")
    port = env.get("APP_PORT", "—")
    print("")
    print(f"{C_CYAN}{C_BOLD}=== Pintra Bot Status ==={C_RESET}")
    print(f"  Install Dir   : {APP_DIR}")
    print(f"  Port          : {C_BOLD}{port}{C_RESET}")
    print(f"  Admin Panel   : {C_GREEN}{pub}{apath}{C_RESET}")
    print(f"  User Portal   : {C_GREEN}{pub}/portal{C_RESET}")
    print(f"  Admin User    : {env.get('ADMIN_USERNAME', 'admin')}")
    print(f"  PasarGuard    : {env.get('PASARGUARD_URL', '—')}")
    print(f"  NovinoPay CB  : {env.get('NOVINOPAY_CALLBACK_URL') or (pub + '/pay/callback')}")
    print(f"  DB Stats      : {stats['customers']} users | {stats['accounts']} VPNs | {stats['orders']} paid orders | {stats['revenue']:,} T")
    print("")
    if sys.platform == "linux":
        _run(["systemctl", "status", SERVICE_NAME, "--no-pager", "-n", "8"])


def action_logs() -> None:
    print(f"{C_DIM}Press Ctrl+C to exit live logs...{C_RESET}")
    cmd = ["journalctl", "-u", SERVICE_NAME, "-f", "-n", "50"]
    if sys.platform == "linux" and os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    _run(cmd)


def action_change_admin_password() -> None:
    env = read_env()
    curr_user = env.get("ADMIN_USERNAME", "admin")
    new_user = input(f"Admin username [current: {curr_user}]: ").strip() or curr_user
    while True:
        pw1 = getpass.getpass("New admin password (min 8 chars): ")
        if len(pw1) < 8:
            print(f"{C_YELLOW}[WARN] Password must be at least 8 characters.{C_RESET}")
            continue
        pw2 = getpass.getpass("Confirm new password: ")
        if pw1 != pw2:
            print(f"{C_YELLOW}[WARN] Passwords do not match.{C_RESET}")
            continue
        break
    pw_hash = hash_password(pw1)
    update_env_values({
        "ADMIN_USERNAME": new_user,
        "ADMIN_PASSWORD": "",
        "ADMIN_PASSWORD_HASH": pw_hash,
    })
    print(f"{C_GREEN}[OK] Admin credentials updated in .env.{C_RESET}")
    _systemctl("restart")


def action_change_admin_path() -> None:
    env = read_env()
    curr = env.get("ADMIN_PATH", "/admin")
    suggested = f"/panel-{secrets.token_hex(4)}"
    print(f"Current Admin URL path: {C_CYAN}{curr}{C_RESET}")
    new_path = input(f"New Admin path [Enter for random '{suggested}']: ").strip() or suggested
    if not new_path.startswith("/"):
        new_path = "/" + new_path
    update_env_values({"ADMIN_PATH": new_path})
    print(f"{C_GREEN}[OK] ADMIN_PATH updated to {new_path}{C_RESET}")
    _systemctl("restart")


def action_change_port_and_url() -> None:
    env = read_env()
    curr_port = int(env.get("APP_PORT") or 8745)
    curr_pub = env.get("PUBLIC_BASE_URL", f"http://127.0.0.1:{curr_port}")
    raw_port = input(f"New port (1-65535) [current: {curr_port}]: ").strip()
    new_port = curr_port
    if raw_port:
        if not raw_port.isdigit() or not (1 <= int(raw_port) <= 65535):
            print(f"{C_RED}[ERROR] Invalid port.{C_RESET}")
            return
        new_port = int(raw_port)
        if not _is_port_free(new_port, current_port=curr_port):
            print(f"{C_RED}[ERROR] Port {new_port} is already in use by another process!{C_RESET}")
            return
    new_pub = input(f"Public Base URL [current: {curr_pub}]: ").strip() or curr_pub
    update_env_values({"APP_PORT": str(new_port), "PUBLIC_BASE_URL": new_pub})
    print(f"{C_GREEN}[OK] Port ({new_port}) and PUBLIC_BASE_URL ({new_pub}) updated.{C_RESET}")
    _systemctl("restart")


def action_edit_integrations() -> None:
    env = read_env()
    print(f"\n{C_CYAN}Edit Integration Settings (press Enter to keep current):{C_RESET}")
    fields = [
        ("BOT_TOKEN", "Telegram Bot Token", True),
        ("ADMIN_TELEGRAM_IDS", "Admin Telegram IDs (comma-separated)", False),
        ("BACKUP_CHAT_ID", "Backup Telegram Chat ID", False),
        ("PASARGUARD_URL", "PasarGuard Panel URL", False),
        ("PASARGUARD_USERNAME", "PasarGuard Admin Username", False),
        ("PASARGUARD_PASSWORD", "PasarGuard Admin Password", True),
        ("PASARGUARD_API_KEY", "PasarGuard API Key (optional)", True),
        ("IRAN_PROXY_URL", "Iran SOCKS5 Proxy URL (shared for NovinoPay & IPPanel SMS)", True),
        ("NOVINOPAY_MERCHANT_ID", "NovinoPay Merchant ID", False),
        ("NOVINOPAY_CALLBACK_URL", "NovinoPay Callback Relay URL", False),
        ("IPPANEL_API_KEY", "IPPanel Edge API Key (SMS OTP)", True),
        ("IPPANEL_FROM_NUMBER", "IPPanel From Number (e.g. +983000505)", False),
        ("IPPANEL_PATTERN_CODE", "IPPanel Pattern Code", False),
        ("IPPANEL_PARAM_NAME", "IPPanel Pattern Variable Name (e.g. verification-code)", False),
    ]
    updates: Dict[str, str] = {}
    for key, label, is_secret in fields:
        cur = env.get(key, "")
        shown = ("***set***" if cur else "empty") if is_secret else (cur or "empty")
        val = getpass.getpass(f"  {label} [{shown}]: ") if is_secret else input(f"  {label} [{shown}]: ")
        if val.strip():
            updates[key] = val.strip()
    if updates:
        update_env_values(updates)
        print(f"{C_GREEN}[OK] Updated {len(updates)} setting(s).{C_RESET}")
        _systemctl("restart")
    else:
        print(f"{C_DIM}No changes made.{C_RESET}")


def action_backup_now() -> None:
    env = read_env()
    db_path = _resolve_db_path(env)
    if not db_path.exists():
        print(f"{C_RED}[ERROR] Database file not found: {db_path}{C_RESET}")
        return
    import asyncio
    from app.services.backup import create_backup_file

    gz = asyncio.run(create_backup_file(db_path=db_path, prefix="cli_backup"))
    size_kb = gz.stat().st_size / 1024
    print(f"{C_GREEN}[OK] Backup created: {gz} ({size_kb:.1f} KB){C_RESET}")


def action_test_sms(mobile: Optional[str] = None) -> None:
    target = mobile or input("Enter Iranian mobile number for SMS OTP test (e.g. 09120753520): ").strip()
    if not target:
        return
    import asyncio
    from app.config import reset_settings_cache
    from app.services.sms import IPPanelClient

    reset_settings_cache()
    client = IPPanelClient()
    if not client.is_configured:
        print(f"{C_RED}[ERROR] IPPanel is not configured yet. Run 'pintrabot config' first.{C_RESET}")
        return
    test_code = f"{secrets.randbelow(900000) + 100000}"
    print(f"[*] Sending test OTP ({test_code}) to {target} via IPPanel Edge API...")
    ok, msg = asyncio.run(client.send_pattern_otp(target, test_code))
    if ok:
        print(f"{C_GREEN}[OK] {msg} (code: {test_code}){C_RESET}")
    else:
        print(f"{C_RED}[FAIL] {msg}{C_RESET}")


def action_update() -> None:
    script = APP_DIR / "deploy" / "update.sh"
    if script.exists():
        _run(["bash", str(script)])
    else:
        print(f"{C_RED}[ERROR] {script} not found.{C_RESET}")


def interactive_menu() -> None:
    while True:
        env = read_env()
        port = env.get("APP_PORT", "?")
        apath = env.get("ADMIN_PATH", "/admin")
        print("")
        print(f"{C_CYAN}{C_BOLD}╔══════════════════════════════════════════════╗{C_RESET}")
        print(f"{C_CYAN}{C_BOLD}║         ⚡ Pintra Bot — Admin CLI            ║{C_RESET}")
        print(f"{C_CYAN}{C_BOLD}╚══════════════════════════════════════════════╝{C_RESET}")
        print(f"  {C_DIM}Port: {port} | Admin Path: {apath}{C_RESET}")
        print("")
        print("  1) 📊 Status & Quick Stats")
        print("  2) 📜 Live Logs (journalctl -f)")
        print("  3) 🔄 Restart Service")
        print("  4) ⏹  Stop / ▶ Start Service")
        print("  5) 🔑 Change Admin Username & Password")
        print("  6) 🛡  Change Secret Admin URL Path")
        print("  7) 🌐 Change Port & Public URL")
        print("  8) ⚙️  Edit Telegram / PasarGuard / NovinoPay Settings")
        print("  9) 💾 Create Instant DB Backup (.db.gz)")
        print(" 10) ⬆️  Update Pintra Bot from GitHub")
        print("  0) 🚪 Exit")
        print("")
        try:
            choice = input("Select option [0-10]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            break

        if choice == "1":
            action_status()
        elif choice == "2":
            action_logs()
        elif choice == "3":
            _systemctl("restart")
        elif choice == "4":
            sub = input("Type 'stop' or 'start': ").strip().lower()
            if sub in ("stop", "start"):
                _systemctl(sub)
        elif choice == "5":
            action_change_admin_password()
        elif choice == "6":
            action_change_admin_path()
        elif choice == "7":
            action_change_port_and_url()
        elif choice == "8":
            action_edit_integrations()
        elif choice == "9":
            action_backup_now()
        elif choice == "10":
            action_update()
        elif choice == "0":
            break
        else:
            print(f"{C_YELLOW}Invalid option.{C_RESET}")


def main() -> None:
    args = sys.argv[1:]
    if not args:
        interactive_menu()
        return
    cmd = args[0].lower()
    if cmd == "status":
        action_status()
    elif cmd in ("logs", "log"):
        action_logs()
    elif cmd in ("restart", "start", "stop"):
        _systemctl(cmd)
    elif cmd in ("passwd", "password"):
        action_change_admin_password()
    elif cmd == "path":
        action_change_admin_path()
    elif cmd == "port":
        action_change_port_and_url()
    elif cmd == "config":
        action_edit_integrations()
    elif cmd == "backup":
        action_backup_now()
    elif cmd in ("testsms", "test-sms"):
        action_test_sms(args[1] if len(args) > 1 else None)
    elif cmd == "update":
        action_update()
    else:
        print("Usage: pintrabot [status|logs|restart|start|stop|passwd|path|port|config|backup|testsms|update]")
        sys.exit(1)


if __name__ == "__main__":
    main()
