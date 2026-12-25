from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.config import get_settings

from app.db.database import get_session_factory, get_setting
from app.db.models import Invoice, Order
from app.services.monitor import process_pasarguard_webhook
from app.services.novinopay import NovinoPayClient
from app.services.orders import fulfill_paid_order
from app.services.pasarguard import PasarGuardClient
from app.utils import format_tomans, to_jalali_str

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@router.get("/health")
async def health_check():
    return JSONResponse({"status": "ok", "service": "pintra-bot"})


@router.get("/pay/callback", response_class=HTMLResponse)
async def novinopay_callback(request: Request):
    # Case-insensitive query lookup (matching /asanpardakht/callback.php)
    params = {k.lower(): v for k, v in request.query_params.items()}
    authority = (params.get("authority") or "").strip()
    payment_status = (params.get("paymentstatus") or params.get("status") or "").strip()

    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")

        if not authority:
            return templates.TemplateResponse(
                request,
                "payment_result.html",
                {
                    "brand": brand,
                    "success": False,
                    "message": "اطلاعات تراکنش (Authority) از درگاه دریافت نشد.",
                    "details": {},
                },
            )

        invoice = (
            await session.execute(select(Invoice).where(Invoice.authority == authority))
        ).scalar_one_or_none()
        if invoice is None:
            return templates.TemplateResponse(
                request,
                "payment_result.html",
                {
                    "brand": brand,
                    "success": False,
                    "message": "تراکنشی با این شناسه در سیستم یافت نشد.",
                    "details": {"کد رهگیری درگاه": authority},
                },
            )

        order = await session.get(Order, invoice.order_id)
        assert order is not None

        # Idempotent check
        if invoice.status == "paid":
            if order.status != "provisioned":
                bot = getattr(request.app.state, "bot", None)
                await fulfill_paid_order(session, order, invoice, bot=bot)
            return templates.TemplateResponse(
                request,
                "payment_result.html",
                {
                    "brand": brand,
                    "success": True,
                    "message": "این تراکنش پیش‌تر با موفقیت تایید و سرویس شما فعال شده است.",
                    "details": {
                        "شماره فاکتور": invoice.invoice_code,
                        "مبلغ": format_tomans(invoice.amount_tomans),
                        "کد پیگیری (RefID)": invoice.ref_id or invoice.trans_id or "—",
                        "شماره کارت": invoice.card_pan or "—",
                    },
                },
            )

        # Check explicit gateway cancel/failure status
        norm_status = payment_status.upper()
        if norm_status and norm_status not in ("OK", "100", "1", "SUCCESS", "TRUE"):
            invoice.status = "failed"
            invoice.failed_reason = f"لغو توسط کاربر یا ناموفق در بانک ({payment_status})"
            order.status = "cancelled"
            await session.commit()
            return templates.TemplateResponse(
                request,
                "payment_result.html",
                {
                    "brand": brand,
                    "success": False,
                    "message": "پرداخت توسط شما لغو شد یا در درگاه بانک ناموفق بود. در صورت کسر وجه، حداکثر تا ۷۲ ساعت به حساب شما بازمی‌گردد.",
                    "details": {
                        "شماره فاکتور": invoice.invoice_code,
                        "مبلغ": format_tomans(invoice.amount_tomans),
                    },
                },
            )

        # Verify with NovinoPay IPG v2
        novino = getattr(request.app.state, "novino_client", None) or NovinoPayClient()
        vres = await novino.verify_payment(authority=authority, amount_rials=invoice.amount_rials)

        if not vres.success:
            invoice.status = "verification_failed"
            invoice.failed_reason = vres.message
            await session.commit()
            return templates.TemplateResponse(
                request,
                "payment_result.html",
                {
                    "brand": brand,
                    "success": False,
                    "message": vres.message,
                    "details": {
                        "شماره فاکتور": invoice.invoice_code,
                        "کد رهگیری درگاه": authority,
                    },
                },
            )

        # Mark paid & fulfill order on PasarGuard
        invoice.status = "paid"
        invoice.ref_id = vres.ref_id or invoice.trans_id or ""
        invoice.card_pan = vres.card_pan
        invoice.paid_at = datetime.now(timezone.utc)
        order.status = "paid"
        await session.commit()

        bot = getattr(request.app.state, "bot", None)
        pg_client = getattr(request.app.state, "pg_client", None)
        ok, prov_msg = await fulfill_paid_order(session, order, invoice, pg_client=pg_client, bot=bot)

        details = {
            "شماره فاکتور": invoice.invoice_code,
            "مبلغ پرداخت‌شده": format_tomans(invoice.amount_tomans),
            "کد پیگیری (RefID)": invoice.ref_id or "—",
            "تاریخ": to_jalali_str(invoice.paid_at),
        }
        if invoice.card_pan:
            details["شماره کارت"] = invoice.card_pan
        if order.target_username:
            details["نام سرویس"] = order.target_username

        return templates.TemplateResponse(
            request,
            "payment_result.html",
            {
                "brand": brand,
                "success": True,
                "message": (
                    "پرداخت با موفقیت تایید شد و سرویس شما فعال گردید. فاکتور به تلگرام شما ارسال شد."
                    if ok
                    else f"پرداخت با موفقیت تایید شد ({prov_msg})."
                ),
                "details": details,
            },
        )


@router.post("/webhook/pasarguard")
async def pasarguard_webhook(request: Request):
    secret = get_settings().webhook_secret.strip()
    if secret:
        provided = (
            request.headers.get("x-webhook-secret")
            or request.query_params.get("secret")
            or ""
        ).strip()
        if not hmac.compare_digest(provided, secret):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)

    factory = get_session_factory()
    bot = getattr(request.app.state, "bot", None)
    pg_client = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
    async with factory() as session:
        notified = await process_pasarguard_webhook(payload, session, pg_client, bot=bot)
    return JSONResponse({"ok": True, "notified": notified})
