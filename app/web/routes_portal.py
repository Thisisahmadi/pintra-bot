from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, select

from app.config import get_settings
from app.db.database import get_session_factory, get_setting
from app.db.models import CustomPlanConfig, Customer, Invoice, Order, Plan, VpnAccount
from app.services.orders import create_order_and_payment, fulfill_paid_order, order_type_label
from app.services.pasarguard import PasarGuardClient
from app.services.pricing import CustomPlanValidationError, calculate_custom_plan_price
from app.services.referral import find_referrer_by_mobile
from app.services.sms import IPPanelClient, generate_and_store_otp, verify_stored_otp
from app.utils import (
    format_bytes_gb,
    format_plan_label_fa,
    format_tomans,
    generate_referral_code,
    hash_password,
    normalize_mobile,
    to_jalali_str,
    ts_to_jalali_str,
    verify_password,
)
from app.web.auth import (
    USER_SESSION_COOKIE_NAME,
    USER_SESSION_MAX_AGE,
    clear_failed_logins,
    clear_ip_handoff,
    create_user_session_token,
    get_client_ip,
    get_logged_in_customer_id,
    is_rate_limited,
    lookup_ip_handoff,
    record_failed_login,
    record_ip_handoff,
    set_persistent_user_cookie,
    verify_magic_login_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/portal")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["format_tomans"] = format_tomans
templates.env.globals["format_plan_label_fa"] = format_plan_label_fa
templates.env.globals["format_bytes_gb"] = format_bytes_gb
templates.env.globals["to_jalali"] = to_jalali_str
templates.env.globals["ts_to_jalali"] = ts_to_jalali_str
templates.env.globals["order_type_label"] = order_type_label


async def _get_portal_customer(request: Request) -> Optional[Customer]:
    cid = get_logged_in_customer_id(request)
    if cid is None:
        # Seamless Add-to-Home-Screen PWA handoff via recent authenticated IP
        cid = lookup_ip_handoff(get_client_ip(request))
    if cid is None:
        return None
    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, cid)
        if cust and cust.is_approved and not cust.is_banned:
            return cust
    return None


@router.get("/magic")
async def portal_magic_login(request: Request, t: str = ""):
    """Direct 1-click login from Telegram bot (no password or SMS needed)."""
    cid = verify_magic_login_token(t.strip())
    if cid is None:
        return RedirectResponse(url="/portal/login?err=لینک+ورود+منقضی+شده+است؛+دوباره+از+ربات+بگیرید", status_code=303)
    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, cid)
        if not cust or not cust.is_approved or cust.is_banned:
            return RedirectResponse(url="/portal/login?err=حساب+شما+مجاز+نیست", status_code=303)

    record_ip_handoff(get_client_ip(request), cust.id)
    resp = RedirectResponse(url="/portal", status_code=303)
    set_persistent_user_cookie(resp, cust.id)
    return resp


# ==============================================================================
# PWA Assets (Manifest, Service Worker, Vector App Icon)
# ==============================================================================
@router.get("/manifest.json")
async def portal_manifest():
    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "Pintra")
    return JSONResponse(
        {
            "name": f"پنل کاربری {brand}",
            "short_name": "Pintra",
            "start_url": "/portal",
            "scope": "/portal",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#050814",
            "theme_color": "#050814",
            "dir": "rtl",
            "lang": "fa",
            "icons": [
                {"src": "/portal/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
            ],
        },
        media_type="application/manifest+json",
    )


@router.get("/icon.svg")
async def portal_icon_svg():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#0ea5e9"/><stop offset="100%" stop-color="#10b981"/>'
        '</linearGradient></defs>'
        '<rect width="512" height="512" rx="112" fill="url(#g)"/>'
        '<path d="M286 96L136 280h112l-22 136 150-184H264l22-136z" fill="#ffffff"/>'
        '</svg>'
    )
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/sw.js")
async def portal_service_worker():
    js = (
        "self.addEventListener('install', (e) => { self.skipWaiting(); });\n"
        "self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });\n"
        "self.addEventListener('fetch', (e) => { e.respondWith(fetch(e.request)); });\n"
    )
    return Response(content=js, media_type="application/javascript", headers={"Service-Worker-Allowed": "/portal"})


@router.post("/otp/send")
async def portal_otp_send(request: Request, mobile: str = Form(...)):
    ip = get_client_ip(request)
    if is_rate_limited(f"otp:{ip}"):
        return JSONResponse({"ok": False, "err": "تعداد درخواست‌ها زیاد است. چند دقیقه دیگر تلاش کنید."}, status_code=429)

    norm = normalize_mobile(mobile)
    if not norm:
        return JSONResponse({"ok": False, "err": "شماره موبایل معتبر نیست (مثال: 09123456789)."}, status_code=400)

    # Enforce: only users already approved in the Telegram bot (or pre-approved) can login
    factory = get_session_factory()
    async with factory() as session:
        cust = (await session.execute(select(Customer).where(Customer.mobile == norm))).scalar_one_or_none()
        if not cust or not cust.is_approved or cust.is_banned:
            record_failed_login(f"otp:{ip}")
            return JSONResponse(
                {"ok": False, "err": "این شماره موبایل در ربات تلگرام تایید نشده است. لطفاً ابتدا در ربات عضو شوید."},
                status_code=403,
            )

    sms_client = getattr(request.app.state, "sms_client", None) or IPPanelClient()
    if not sms_client.is_configured:
        return JSONResponse({"ok": False, "err": "ورود پیامکی فعال نیست؛ لطفاً با رمز عبور وارد شوید."}, status_code=400)

    code, err = generate_and_store_otp(norm)
    if err or not code:
        return JSONResponse({"ok": False, "err": err}, status_code=429)

    ok, msg = await sms_client.send_pattern_otp(norm, code)
    if not ok:
        return JSONResponse({"ok": False, "err": msg}, status_code=502)
    return JSONResponse({"ok": True, "msg": "کد تایید ۶ رقمی به شماره شما پیامک شد."})


@router.post("/otp/verify")
async def portal_otp_verify(request: Request, mobile: str = Form(...), code: str = Form(...)):
    norm = normalize_mobile(mobile)
    if not norm:
        return JSONResponse({"ok": False, "err": "شماره موبایل معتبر نیست."}, status_code=400)

    ok, msg = verify_stored_otp(norm, code)
    if not ok:
        return JSONResponse({"ok": False, "err": msg}, status_code=400)

    factory = get_session_factory()
    async with factory() as session:
        cust = (await session.execute(select(Customer).where(Customer.mobile == norm))).scalar_one_or_none()
        if not cust or not cust.is_approved or cust.is_banned:
            return JSONResponse({"ok": False, "err": "حساب شما در ربات تایید نشده است."}, status_code=403)

    record_ip_handoff(get_client_ip(request), cust.id)
    resp = JSONResponse({"ok": True, "redirect": "/portal"})
    set_persistent_user_cookie(resp, cust.id)
    return resp


@router.get("/login", response_class=HTMLResponse)
async def portal_login_page(request: Request):
    # If already logged in with persistent 90-day cookie, go straight to /portal!
    if await _get_portal_customer(request):
        return RedirectResponse(url="/portal", status_code=303)
    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
    sms_enabled = (getattr(request.app.state, "sms_client", None) or IPPanelClient()).is_configured
    return templates.TemplateResponse(
        request,
        "portal_login.html",
        {
            "brand": brand,
            "sms_enabled": sms_enabled,
            "error": request.query_params.get("err", ""),
            "msg": request.query_params.get("msg", ""),
        },
    )


@router.post("/login", response_class=HTMLResponse)
async def portal_login_submit(
    request: Request,
    mobile: str = Form(...),
    password: str = Form(...),
):
    ip = get_client_ip(request)
    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        if is_rate_limited(f"portal:{ip}"):
            return templates.TemplateResponse(
                request,
                "portal_login.html",
                {"brand": brand, "error": "تعداد تلاش‌های ناموفق زیاد است. ۱۰ دقیقه دیگر امتحان کنید.", "msg": ""},
                status_code=429,
            )

        norm = normalize_mobile(mobile)
        if not norm:
            return templates.TemplateResponse(
                request,
                "portal_login.html",
                {"brand": brand, "error": "شماره موبایل معتبر نیست (مثال: 09123456789).", "msg": ""},
                status_code=400,
            )

        cust = (await session.execute(select(Customer).where(Customer.mobile == norm))).scalar_one_or_none()
        if not cust or not cust.is_approved or cust.is_banned:
            record_failed_login(f"portal:{ip}")
            return templates.TemplateResponse(
                request,
                "portal_login.html",
                {"brand": brand, "error": "حسابی با این شماره یافت نشد یا مجاز نیست. اگر عضو جدید هستید ثبت‌نام کنید.", "msg": ""},
                status_code=401,
            )

        if not cust.web_password_hash:
            return templates.TemplateResponse(
                request,
                "portal_login.html",
                {
                    "brand": brand,
                    "error": "برای این حساب هنوز رمز پنل وب تنظیم نشده است. در ربات تلگرام از بخش «حساب کاربری ← رمز پنل وب» رمز بگیرید یا در صفحه ثبت‌نام با شماره معرف رمز تنظیم کنید.",
                    "msg": "",
                },
                status_code=401,
            )

        if not verify_password(password, cust.web_password_hash):
            record_failed_login(f"portal:{ip}")
            return templates.TemplateResponse(
                request,
                "portal_login.html",
                {"brand": brand, "error": "شماره موبایل یا رمز عبور اشتباه است.", "msg": ""},
                status_code=401,
            )

    clear_failed_logins(f"portal:{ip}")
    record_ip_handoff(ip, cust.id)
    resp = RedirectResponse(url="/portal", status_code=303)
    set_persistent_user_cookie(resp, cust.id)
    return resp


@router.get("/register", response_class=HTMLResponse)
async def portal_register_page(request: Request):
    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        invite_only = (await get_setting(session, "invite_only_enabled", "true")).lower() == "true"
    return templates.TemplateResponse(
        request,
        "portal_register.html",
        {"brand": brand, "invite_only": invite_only, "error": ""},
    )


@router.post("/register", response_class=HTMLResponse)
async def portal_register_submit(
    request: Request,
    full_name: str = Form(...),
    mobile: str = Form(...),
    password: str = Form(...),
    referrer_mobile: str = Form(""),
):
    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        invite_only = (await get_setting(session, "invite_only_enabled", "true")).lower() == "true"

        def _err(msg: str, code: int = 400):
            return templates.TemplateResponse(
                request,
                "portal_register.html",
                {"brand": brand, "invite_only": invite_only, "error": msg},
                status_code=code,
            )

        norm_mobile = normalize_mobile(mobile)
        if not norm_mobile:
            return _err("شماره موبایل معتبر نیست (مثال: 09123456789).")
        if len(full_name.strip()) < 3:
            return _err("لطفاً نام و نام خانوادگی معتبر وارد کنید.")
        if len(password) < 6:
            return _err("رمز عبور باید حداقل ۶ کاراکتر باشد.")

        existing = (await session.execute(select(Customer).where(Customer.mobile == norm_mobile))).scalar_one_or_none()
        if existing:
            if existing.web_password_hash:
                return _err("این شماره موبایل قبلاً در پنل وب ثبت شده است؛ لطفاً وارد شوید.")
            # Existing bot/root user setting their web password for the first time
            if existing.is_approved and not existing.is_banned:
                existing.web_password_hash = hash_password(password)
                if not existing.full_name:
                    existing.full_name = full_name.strip()
                await session.commit()
                token = create_user_session_token(existing.id)
                resp = RedirectResponse(url="/portal?msg=رمز+پنل+وب+تنظیم+شد", status_code=303)
                resp.set_cookie(
                    key=USER_SESSION_COOKIE_NAME,
                    value=token,
                    max_age=USER_SESSION_MAX_AGE,
                    httponly=True,
                    secure=get_settings().cookie_secure,
                    samesite="lax",
                )
                return resp
            return _err("حساب شما تایید نشده یا مسدود است.")

        # Brand new user -> enforce Invite-Only referrer mobile
        ref_id = None
        if invite_only:
            norm_ref = normalize_mobile(referrer_mobile)
            if not norm_ref:
                return _err("در سیستم دعوت‌نامه‌ای وارد کردن شماره موبایل معرف الزامی است.")
            if norm_ref == norm_mobile:
                return _err("نمی‌توانید شماره خودتان را به عنوان معرف وارد کنید.")
            referrer = await find_referrer_by_mobile(session, norm_ref)
            if not referrer:
                return _err("شماره موبایل معرف در سیستم ثبت نشده است.")
            ref_id = referrer.id

        cust = Customer(
            full_name=full_name.strip(),
            mobile=norm_mobile,
            referred_by_id=ref_id,
            is_approved=True,
            referral_code=generate_referral_code(),
            web_password_hash=hash_password(password),
        )
        session.add(cust)
        await session.commit()

    token = create_user_session_token(cust.id)
    resp = RedirectResponse(url="/portal?msg=ثبت‌نام+با+موفقیت+انجام+شد", status_code=303)
    resp.set_cookie(
        key=USER_SESSION_COOKIE_NAME,
        value=token,
        max_age=USER_SESSION_MAX_AGE,
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
    )
    return resp


@router.post("/logout")
async def portal_logout(request: Request):
    clear_ip_handoff(get_client_ip(request))
    resp = RedirectResponse(url="/portal/login", status_code=303)
    resp.delete_cookie(USER_SESSION_COOKIE_NAME)
    return resp


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def portal_dashboard(request: Request):
    cust = await _get_portal_customer(request)
    if not cust:
        return RedirectResponse(url="/portal/login", status_code=303)

    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        support_text = await get_setting(session, "support_text", "")
        accounts = (
            await session.execute(
                select(VpnAccount).where(VpnAccount.customer_id == cust.id).order_by(desc(VpnAccount.id))
            )
        ).scalars().all()

    pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
    services = []
    for acc in accounts:
        udata = None
        try:
            udata = await pg.get_user(acc.pasarguard_username)
        except Exception as exc:
            logger.warning("Portal fetch user %s failed: %s", acc.pasarguard_username, exc)
        sub_url = pg.build_subscription_url(udata or {})
        used = int((udata or {}).get("used_traffic") or 0)
        limit = int((udata or {}).get("data_limit") or 0)
        rem = max(0, limit - used) if limit > 0 else None
        np = (udata or {}).get("next_plan")
        services.append(
            {
                "username": acc.pasarguard_username,
                "status": str((udata or {}).get("status") or "unknown").lower(),
                "used": used,
                "limit": limit,
                "remaining": rem,
                "expire": (udata or {}).get("expire"),
                "has_next_plan": isinstance(np, dict) and bool(np),
                "sub_url": sub_url,
            }
        )

    record_ip_handoff(get_client_ip(request), cust.id)
    resp = templates.TemplateResponse(
        request,
        "portal_dashboard.html",
        {
            "brand": brand,
            "active": "dashboard",
            "customer": cust,
            "services": services,
            "support_text": support_text,
            "flash": request.query_params.get("msg", ""),
            "flash_err": request.query_params.get("err", ""),
        },
    )
    # Sliding 90-day renewal on every visit so user stays logged in forever
    set_persistent_user_cookie(resp, cust.id)
    return resp


@router.get("/shop", response_class=HTMLResponse)
async def portal_shop(request: Request, mode: str = "", target: str = ""):
    cust = await _get_portal_customer(request)
    if not cust:
        return RedirectResponse(url="/portal/login", status_code=303)

    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        plans = (
            await session.execute(
                select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.sort_order.asc(), Plan.id.asc())
            )
        ).scalars().all()
        custom_cfg = await session.get(CustomPlanConfig, 1)
        accounts = (
            await session.execute(
                select(VpnAccount).where(VpnAccount.customer_id == cust.id).order_by(desc(VpnAccount.id))
            )
        ).scalars().all()

    target = target.strip()
    if mode not in ("new", "renew_now"):
        if accounts:
            mode = "renew_now"
            if not target:
                target = accounts[0].pasarguard_username
        else:
            mode = "new"
    elif mode == "renew_now" and not target and accounts:
        target = accounts[0].pasarguard_username

    resp = templates.TemplateResponse(
        request,
        "portal_shop.html",
        {
            "brand": brand,
            "active": "shop",
            "customer": cust,
            "plans": plans,
            "custom_cfg": custom_cfg,
            "accounts": accounts,
            "mode": mode,
            "target": target,
            "flash": request.query_params.get("msg", ""),
            "flash_err": request.query_params.get("err", ""),
        },
    )
    set_persistent_user_cookie(resp, cust.id)
    return resp


@router.post("/shop/buy-plan")
async def portal_buy_fixed_plan(
    request: Request,
    plan_id: int = Form(...),
    mode: str = Form("new"),
    target: str = Form(""),
):
    cust = await _get_portal_customer(request)
    if not cust:
        return RedirectResponse(url="/portal/login", status_code=303)
    if mode not in ("new", "renew_now"):
        return RedirectResponse(url="/portal/shop?err=نوع+سفارش+نامعتبر+است", status_code=303)
    if mode == "renew_now" and not target.strip():
        return RedirectResponse(url="/portal/shop?err=لطفاً+سرویس+مورد+نظر+برای+تمدید+را+انتخاب+کنید", status_code=303)

    factory = get_session_factory()
    async with factory() as session:
        plan = await session.get(Plan, plan_id)
        db_cust = await session.get(Customer, cust.id)
        if not plan or not plan.is_active or not db_cust:
            return RedirectResponse(url="/portal/shop?err=پلن+مورد+نظر+موجود+نیست", status_code=303)

        novino = getattr(request.app.state, "novino_client", None)
        order, invoice, req_res = await create_order_and_payment(
            session=session,
            customer=db_cust,
            order_type=mode,
            plan_title=plan.title,
            data_limit_gb=plan.data_limit_gb,
            duration_days=plan.duration_days,
            total_tomans=plan.price_tomans,
            plan_id=plan.id,
            is_custom_plan=False,
            target_username=target.strip() or None,
            novino_client=novino,
        )
        if order.payable_tomans == 0:
            bot = getattr(request.app.state, "bot", None)
            pg = getattr(request.app.state, "pg_client", None)
            ok, msg = await fulfill_paid_order(session, order, invoice, pg_client=pg, bot=bot)
            if ok:
                return RedirectResponse(url="/portal?msg=با+اعتبار+کیف+پول+پرداخت+و+فعال+شد", status_code=303)
            return RedirectResponse(url=f"/portal/orders?err={msg[:100]}", status_code=303)

    if not req_res or not req_res.success:
        err = req_res.message if req_res else "خطا در اتصال به درگاه پرداخت"
        return RedirectResponse(url=f"/portal/shop?mode={mode}&target={target}&err={err[:120]}", status_code=303)
    return RedirectResponse(url=req_res.payment_url, status_code=303)


@router.post("/shop/buy-custom")
async def portal_buy_custom_plan(
    request: Request,
    gb: int = Form(...),
    days: int = Form(...),
    mode: str = Form("new"),
    target: str = Form(""),
):
    cust = await _get_portal_customer(request)
    if not cust:
        return RedirectResponse(url="/portal/login", status_code=303)
    if mode not in ("new", "renew_now"):
        return RedirectResponse(url="/portal/shop?err=نوع+سفارش+نامعتبر+است", status_code=303)
    if mode == "renew_now" and not target.strip():
        return RedirectResponse(url="/portal/shop?err=لطفاً+سرویس+مورد+نظر+برای+تمدید+را+انتخاب+کنید", status_code=303)

    factory = get_session_factory()
    async with factory() as session:
        cfg = await session.get(CustomPlanConfig, 1)
        db_cust = await session.get(Customer, cust.id)
        if not cfg or not cfg.enabled or not db_cust:
            return RedirectResponse(url="/portal/shop?err=پلن+دلخواه+غیرفعال+است", status_code=303)
        try:
            bd = calculate_custom_plan_price(cfg, gb, days)
        except CustomPlanValidationError as exc:
            return RedirectResponse(url=f"/portal/shop?mode={mode}&target={target}&err={str(exc)}", status_code=303)

        novino = getattr(request.app.state, "novino_client", None)
        order, invoice, req_res = await create_order_and_payment(
            session=session,
            customer=db_cust,
            order_type=mode,
            plan_title=f"پلن دلخواه ({gb} گیگ / {days} روز)",
            data_limit_gb=gb,
            duration_days=days,
            total_tomans=bd.total_tomans,
            is_custom_plan=True,
            target_username=target.strip() or None,
            novino_client=novino,
        )
        if order.payable_tomans == 0:
            bot = getattr(request.app.state, "bot", None)
            pg = getattr(request.app.state, "pg_client", None)
            ok, msg = await fulfill_paid_order(session, order, invoice, pg_client=pg, bot=bot)
            if ok:
                return RedirectResponse(url="/portal?msg=با+اعتبار+کیف+پول+پرداخت+و+فعال+شد", status_code=303)
            return RedirectResponse(url=f"/portal/orders?err={msg[:100]}", status_code=303)

    if not req_res or not req_res.success:
        err = req_res.message if req_res else "خطا در اتصال به درگاه پرداخت"
        return RedirectResponse(url=f"/portal/shop?mode={mode}&target={target}&err={err[:120]}", status_code=303)
    return RedirectResponse(url=req_res.payment_url, status_code=303)


@router.get("/orders", response_class=HTMLResponse)
async def portal_orders(request: Request):
    cust = await _get_portal_customer(request)
    if not cust:
        return RedirectResponse(url="/portal/login", status_code=303)

    factory = get_session_factory()
    async with factory() as session:
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        orders = (
            await session.execute(
                select(Order).where(Order.customer_id == cust.id).order_by(desc(Order.id)).limit(100)
            )
        ).scalars().all()
        invs = {
            inv.order_id: inv
            for inv in (
                await session.execute(
                    select(Invoice).where(Invoice.order_id.in_([o.id for o in orders]))
                )
            ).scalars().all()
        } if orders else {}

    resp = templates.TemplateResponse(
        request,
        "portal_orders.html",
        {
            "brand": brand,
            "active": "orders",
            "customer": cust,
            "orders": orders,
            "invoices": invs,
            "flash": request.query_params.get("msg", ""),
            "flash_err": request.query_params.get("err", ""),
        },
    )
    set_persistent_user_cookie(resp, cust.id)
    return resp
