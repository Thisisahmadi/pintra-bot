from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import httpx

from app.config import Settings, get_settings
from app.utils import normalize_mobile

logger = logging.getLogger(__name__)

OTP_TTL_SECONDS = 300       # 5 minutes
OTP_RESEND_COOLDOWN = 60    # 60 seconds
OTP_MAX_ATTEMPTS = 5


@dataclass
class _OtpEntry:
    code: str
    expires_at: float
    sent_at: float
    attempts: int = 0


_otp_store: Dict[str, _OtpEntry] = {}


def _to_e164_iran(mobile: str) -> str:
    norm = normalize_mobile(mobile)
    if not norm:
        return mobile
    return "+98" + norm[1:]


class IPPanelClient:
    """
    Async client for IPPanel Edge API v1 Pattern SMS:
      POST https://edge.ippanel.com/v1/api/send
    Docs: https://docs.ippanel.com/docs/
    """

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    @property
    def is_configured(self) -> bool:
        return bool(
            self.settings.ippanel_api_key.strip()
            and self.settings.ippanel_pattern_code.strip()
            and self.settings.ippanel_from_number.strip()
        )

    async def send_pattern_otp(self, mobile: str, code: str) -> Tuple[bool, str]:
        if not self.is_configured:
            return False, "تنظیمات پنل پیامکی IPPanel در .env کامل نیست."

        recipient = _to_e164_iran(mobile)
        param_name = self.settings.ippanel_param_name.strip() or "code"
        payload = {
            "sending_type": "pattern",
            "from_number": self.settings.ippanel_from_number.strip(),
            "code": self.settings.ippanel_pattern_code.strip(),
            "recipients": [recipient],
            "params": {param_name: str(code)},
        }
        headers = {
            "Authorization": self.settings.ippanel_api_key.strip(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        url = self.settings.ippanel_api_url.strip() or "https://edge.ippanel.com/v1/api/send"

        # Try direct first, then fallback to SOCKS5 proxy if configured
        proxies_to_try: list[Optional[str]] = [None]
        fallback_proxy = (
            self.settings.ippanel_proxy_url.strip() or self.settings.novinopay_proxy_url.strip()
        )
        if fallback_proxy:
            proxies_to_try.append(fallback_proxy)

        last_err = "خطا در ارسال پیامک"
        for proxy in proxies_to_try:
            try:
                async with httpx.AsyncClient(
                    proxy=proxy,
                    timeout=httpx.Timeout(15.0, connect=8.0),
                    verify=True,
                ) as client:
                    resp = await client.post(url, json=payload, headers=headers)

                if 200 <= resp.status_code < 300:
                    try:
                        data = resp.json()
                    except Exception:
                        data = {}
                    # IPPanel Edge returns {"data": ..., "meta": {"status": true, ...}} or HTTP 200
                    meta = data.get("meta") if isinstance(data, dict) else None
                    if isinstance(meta, dict) and meta.get("status") is False:
                        last_err = str(meta.get("message") or f"IPPanel error: {resp.text[:160]}")
                        logger.warning("IPPanel rejected SMS: %s", last_err)
                        return False, last_err
                    return True, "کد تایید با موفقیت پیامک شد."

                last_err = f"خطای سرور پیامک (HTTP {resp.status_code}): {resp.text[:160]}"
                logger.warning("IPPanel HTTP %s (proxy=%s): %s", resp.status_code, bool(proxy), resp.text[:200])
                if resp.status_code < 500:
                    # 4xx is an auth/pattern/number issue; no need to retry via proxy
                    return False, last_err
            except Exception as exc:
                last_err = f"خطا در اتصال به IPPanel: {exc}"
                logger.warning("IPPanel connection error (proxy=%s): %s", bool(proxy), exc)

        return False, last_err


def generate_and_store_otp(mobile: str) -> Tuple[Optional[str], str]:
    norm = normalize_mobile(mobile)
    if not norm:
        return None, "شماره موبایل معتبر نیست."
    now = time.monotonic()
    existing = _otp_store.get(norm)
    if existing and (now - existing.sent_at) < OTP_RESEND_COOLDOWN:
        wait_s = int(OTP_RESEND_COOLDOWN - (now - existing.sent_at))
        return None, f"لطفاً {wait_s} ثانیه صبر کنید و سپس دوباره درخواست کد دهید."
    code = f"{secrets.randbelow(900000) + 100000}"
    _otp_store[norm] = _OtpEntry(code=code, expires_at=now + OTP_TTL_SECONDS, sent_at=now, attempts=0)
    return code, ""


def verify_stored_otp(mobile: str, code: str) -> Tuple[bool, str]:
    norm = normalize_mobile(mobile)
    if not norm:
        return False, "شماره موبایل معتبر نیست."
    entry = _otp_store.get(norm)
    if not entry:
        return False, "کد تایید منقضی شده یا وجود ندارد. لطفاً دوباره کد بگیرید."
    now = time.monotonic()
    if now > entry.expires_at:
        _otp_store.pop(norm, None)
        return False, "کد تایید منقضی شده است. لطفاً دوباره درخواست دهید."
    entry.attempts += 1
    if entry.attempts > OTP_MAX_ATTEMPTS:
        _otp_store.pop(norm, None)
        return False, "تعداد تلاش‌های اشتباه زیاد است. لطفاً کد جدید دریافت کنید."
    if code.strip() != entry.code:
        return False, "کد تایید وارد شده اشتباه است."
    _otp_store.pop(norm, None)
    return True, "تایید شد."
