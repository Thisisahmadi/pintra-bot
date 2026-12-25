from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass
class PaymentRequestResult:
    success: bool
    payment_url: str = ""
    authority: str = ""
    trans_id: str = ""
    message: str = ""


@dataclass
class PaymentVerifyResult:
    success: bool
    already_verified: bool = False
    ref_id: str = ""
    card_pan: str = ""
    status_code: str = ""
    message: str = ""


class NovinoPayClient:
    """
    Async NovinoPay IPG v2 client (ported from Paytakht Dental /asanpardakht).
    Routes requests through optional SOCKS5 proxy so Finland server can reach NovinoPay.
    """

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    async def _post_json(self, url: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        proxy = self.settings.novinopay_proxy_url.strip() or None
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        for attempt in range(1, 3):
            try:
                async with httpx.AsyncClient(
                    proxy=proxy,
                    timeout=httpx.Timeout(25.0, connect=10.0),
                    verify=True,
                    follow_redirects=False,
                ) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                if 0 < resp.status_code < 500:
                    return resp.json()
                logger.warning("NovinoPay attempt %d HTTP %d: %s", attempt, resp.status_code, resp.text[:200])
            except Exception as exc:
                logger.warning("NovinoPay attempt %d error: %s", attempt, exc)
        return None

    async def request_payment(
        self,
        amount_tomans: int,
        invoice_code: str,
        callback_url: str,
        mobile: str = "",
        name: str = "",
        description: str = "پرداخت سرویس پینترا",
    ) -> PaymentRequestResult:
        merchant_id = self.settings.novinopay_merchant_id.strip()
        if not merchant_id:
            return PaymentRequestResult(
                success=False,
                message="کد پذیرنده نوینوپی (NOVINOPAY_MERCHANT_ID) در تنظیمات سرور وارد نشده است.",
            )

        if amount_tomans < 1000 or amount_tomans > 100_000_000:
            return PaymentRequestResult(
                success=False,
                message="مبلغ باید بین ۱٬۰۰۰ تا ۱۰۰٬۰۰۰٬۰۰۰ تومان باشد.",
            )

        payload: Dict[str, Any] = {
            "merchant_id": merchant_id,
            "amount": int(amount_tomans) * 10,  # Rials
            "callback_url": callback_url,
            "callback_method": "GET",
            "invoice_id": invoice_code,
            "description": description[:200],
        }
        if mobile:
            payload["mobile"] = mobile
        if name:
            payload["name"] = name

        result = await self._post_json(self.settings.novinopay_request_url, payload)
        if not isinstance(result, dict):
            return PaymentRequestResult(
                success=False,
                message="خطا در برقراری ارتباط با درگاه پرداخت. لطفاً لحظاتی دیگر تلاش کنید.",
            )

        status = str(result.get("status", ""))
        data = result.get("data") or {}
        if status == "100" and data.get("authority") and data.get("payment_url"):
            return PaymentRequestResult(
                success=True,
                payment_url=str(data["payment_url"]),
                authority=str(data["authority"]),
                trans_id=str(data.get("trans_id") or ""),
            )

        msg = str(result.get("message") or "خطای نامشخص در ایجاد تراکنش درگاه")
        return PaymentRequestResult(success=False, message=msg)

    async def verify_payment(self, authority: str, amount_rials: int) -> PaymentVerifyResult:
        merchant_id = self.settings.novinopay_merchant_id.strip()
        if not merchant_id:
            return PaymentVerifyResult(success=False, message="کد پذیرنده نوینوپی تنظیم نشده است.")

        payload = {
            "merchant_id": merchant_id,
            "amount": int(amount_rials),
            "authority": authority,
        }
        result = await self._post_json(self.settings.novinopay_verify_url, payload)
        if not isinstance(result, dict):
            return PaymentVerifyResult(
                success=False,
                message="ارتباط با سرور نوینوپی برای تایید نهایی برقرار نشد.",
            )

        status_code = str(result.get("status", ""))
        data = result.get("data") or {}
        if status_code in ("100", "101"):
            return PaymentVerifyResult(
                success=True,
                already_verified=(status_code == "101"),
                ref_id=str(data.get("ref_id") or data.get("trans_id") or ""),
                card_pan=str(data.get("card_pan") or ""),
                status_code=status_code,
                message="پرداخت با موفقیت تایید شد.",
            )

        msg = str(result.get("message") or f"تایید تراکنش ناموفق بود (کد: {status_code or 'نامشخص'})")
        return PaymentVerifyResult(success=False, status_code=status_code, message=msg)
