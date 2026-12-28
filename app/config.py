from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(Path(__file__).resolve().parent.parent / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Web & SSL
    app_host: str = Field(default="0.0.0.0", alias="APP_HOST")
    app_port: int = Field(default=8745, alias="APP_PORT")
    public_base_url: str = Field(default="http://127.0.0.1:8745", alias="PUBLIC_BASE_URL")
    ssl_certfile: str = Field(default="", alias="SSL_CERTFILE")
    ssl_keyfile: str = Field(default="", alias="SSL_KEYFILE")
    cookie_secure: bool = Field(default=False, alias="COOKIE_SECURE")
    admin_path: str = Field(default="/admin", alias="ADMIN_PATH")

    # Admin Auth
    admin_username: str = Field(default="admin", alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", alias="ADMIN_PASSWORD")
    admin_password_hash: str = Field(default="", alias="ADMIN_PASSWORD_HASH")
    session_secret: str = Field(default="dev-secret-change-me", alias="SESSION_SECRET")
    webhook_secret: str = Field(default="", alias="WEBHOOK_SECRET")

    # Database
    database_url: str = Field(default="sqlite+aiosqlite:///./data/pintra.db", alias="DATABASE_URL")

    # Telegram
    bot_token: str = Field(default="", alias="BOT_TOKEN")
    admin_telegram_ids: str = Field(default="", alias="ADMIN_TELEGRAM_IDS")
    backup_chat_id: str = Field(default="", alias="BACKUP_CHAT_ID")

    # PasarGuard (Germany)
    pasarguard_url: str = Field(default="", alias="PASARGUARD_URL")
    pasarguard_username: str = Field(default="", alias="PASARGUARD_USERNAME")
    pasarguard_password: str = Field(default="", alias="PASARGUARD_PASSWORD")
    pasarguard_api_key: str = Field(default="", alias="PASARGUARD_API_KEY")
    pasarguard_verify_ssl: bool = Field(default=True, alias="PASARGUARD_VERIFY_SSL")

    # Unified Iran SOCKS5 Proxy (shared by NovinoPay & IPPanel SMS)
    iran_proxy_url: str = Field(default="", alias="IRAN_PROXY_URL")

    # NovinoPay IPG v2
    novinopay_merchant_id: str = Field(default="", alias="NOVINOPAY_MERCHANT_ID")
    novinopay_proxy_url: str = Field(default="", alias="NOVINOPAY_PROXY_URL")
    novinopay_callback_url: str = Field(default="", alias="NOVINOPAY_CALLBACK_URL")
    novinopay_request_url: str = Field(
        default="https://api.novinopay.com/payment/ipg/v2/request",
        alias="NOVINOPAY_REQUEST_URL",
    )
    novinopay_verify_url: str = Field(
        default="https://api.novinopay.com/payment/ipg/v2/verification",
        alias="NOVINOPAY_VERIFY_URL",
    )

    # IPPanel Edge Pattern SMS (OTP for Web Portal)
    ippanel_api_key: str = Field(default="", alias="IPPANEL_API_KEY")
    ippanel_from_number: str = Field(default="+983000505", alias="IPPANEL_FROM_NUMBER")
    ippanel_pattern_code: str = Field(default="", alias="IPPANEL_PATTERN_CODE")
    ippanel_param_name: str = Field(default="code", alias="IPPANEL_PARAM_NAME")
    ippanel_api_url: str = Field(default="https://edge.ippanel.com/v1/api/send", alias="IPPANEL_API_URL")
    ippanel_proxy_url: str = Field(default="", alias="IPPANEL_PROXY_URL")

    # Scheduler & Backup
    monitor_interval_seconds: int = Field(default=60, alias="MONITOR_INTERVAL_SECONDS")
    backup_enabled: bool = Field(default=True, alias="BACKUP_ENABLED")
    backup_hour: int = Field(default=3, alias="BACKUP_HOUR")
    backup_minute: int = Field(default=0, alias="BACKUP_MINUTE")
    timezone: str = Field(default="Asia/Tehran", alias="TIMEZONE")

    @property
    def admin_ids(self) -> List[int]:
        ids: List[int] = []
        for part in self.admin_telegram_ids.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.append(int(part))
        return ids

    @property
    def normalized_admin_path(self) -> str:
        p = (self.admin_path or "/admin").strip()
        if not p.startswith("/"):
            p = "/" + p
        return p.rstrip("/") or "/admin"

    @property
    def sqlite_file_path(self) -> Path:
        url = self.database_url
        for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
            if url.startswith(prefix):
                raw = url[len(prefix):]
                return Path(raw).resolve()
        return Path("./data/pintra.db").resolve()

    @property
    def effective_iran_proxy(self) -> str:
        return (
            self.iran_proxy_url.strip()
            or self.novinopay_proxy_url.strip()
            or self.ippanel_proxy_url.strip()
        )

    @property
    def callback_url(self) -> str:
        if self.novinopay_callback_url.strip():
            return self.novinopay_callback_url.strip()
        return f"{self.public_base_url.rstrip('/')}/pay/callback"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
