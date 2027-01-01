from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, func, or_, select

from app.config import get_settings
from app.db.database import get_all_settings, get_session_factory, set_setting
from app.db.models import (
    BulkBatch,
    BulkRecipient,
    CustomPlanConfig,
    Customer,
    Invoice,
    NotificationLog,
    Order,
    Plan,
    SenderBot,
    VpnAccount,
)
from app.services.backup import create_backup_file, restore_from_bytes, send_backup_to_telegram
from app.services.bulk import execute_bulk_create_and_send, resolve_sender_bot, send_qr_items_with_bot
from app.services.monitor import check_all_accounts_for_next_plan
from app.services.orders import fulfill_paid_order, verify_and_fulfill_pending_invoice
from app.services.pasarguard import PasarGuardClient
from app.services.referral import build_referral_tree, find_referrer_by_mobile, get_ancestry_chain
from app.utils import format_tomans, generate_referral_code, normalize_mobile, to_jalali_str
from app.web.auth import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE,
    check_admin_credentials,
    clear_failed_logins,
    create_session_token,
    get_client_ip,
    is_rate_limited,
    record_failed_login,
    require_admin_redirect,
)

logger = logging.getLogger(__name__)
def _notif_type_label(event_type: str) -> str:
    et = (event_type or "").lower()
    if et == "next_plan_started":
        return "🚀 شروع پلن بعدی"
    if et.startswith("low_traffic_") and et.endswith("mb"):
        raw = et[len("low_traffic_"):-2]
        if raw.isdigit():
            mb = int(raw)
            if mb >= 1024 and mb % 1024 == 0:
                return f"📉 حجم < {mb // 1024} گیگ"
            return f"📉 حجم < {mb} مگ"
    if et.startswith("low_time_") and et.endswith("d"):
        raw = et[len("low_time_"):-1]
        if raw.isdigit():
            return f"⏳ انقضا < {raw} روز"
    return event_type or "نوتیف"


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["format_tomans"] = format_tomans
templates.env.globals["to_jalali"] = to_jalali_str
templates.env.globals["notif_type_label"] = _notif_type_label


def build_admin_router(prefix: str = "/admin") -> APIRouter:
    router = APIRouter(prefix=prefix)

    def _ctx(request: Request, active: str, **extra):
        return {
            "admin_path": prefix,
            "active": active,
            "flash": request.query_params.get("msg", ""),
            "flash_err": request.query_params.get("err", ""),
            **extra,
        }

    def _reply(request: Request, path_suffix: str, msg: str = "", err: str = "", refresh: bool = False):
        if request.headers.get("x-pintra-ajax") == "1":
            return JSONResponse(
                {"ok": not bool(err), "msg": msg, "err": err, "refresh": refresh},
                status_code=200 if not err else 400,
            )
        from urllib.parse import quote_plus
        base = f"{prefix}{path_suffix}"
        if err:
            return RedirectResponse(url=f"{base}?err={quote_plus(err)}", status_code=303)
        if msg:
            return RedirectResponse(url=f"{base}?msg={quote_plus(msg)}", status_code=303)
        return RedirectResponse(url=base, status_code=303)

    # --- Auth ---
    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        return templates.TemplateResponse(
            request, "login.html", {"admin_path": prefix, "error": ""}
        )

    @router.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
    ):
        ip = get_client_ip(request)
        if is_rate_limited(ip):
            return templates.TemplateResponse(
                request,
                "login.html",
                {"admin_path": prefix, "error": "تعداد تلاش‌های ناموفق زیاد است. ۱۰ دقیقه دیگر امتحان کنید."},
                status_code=429,
            )

        if not check_admin_credentials(username.strip(), password):
            record_failed_login(ip)
            return templates.TemplateResponse(
                request,
                "login.html",
                {"admin_path": prefix, "error": "نام کاربری یا رمز عبور اشتباه است."},
                status_code=401,
            )

        clear_failed_logins(ip)
        token = create_session_token(username.strip())
        # Notify admin on Telegram about panel login
        bot = getattr(request.app.state, "bot", None)
        if bot:
            for admin_id in get_settings().admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        f"🔐 <b>ورود موفق به پنل ادمین پینترا</b>\n"
                        f"👤 کاربر: <code>{username.strip()}</code>\n"
                        f"🌐 IP: <code>{ip}</code>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        resp = RedirectResponse(url=f"{prefix}", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=get_settings().cookie_secure,
            samesite="lax",
        )
        return resp

    @router.post("/logout")
    async def logout():
        resp = RedirectResponse(url=f"{prefix}/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp

    # --- Dashboard ---
    @router.get("", response_class=HTMLResponse)
    @router.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir

        factory = get_session_factory()
        async with factory() as session:
            total_customers = (await session.execute(select(func.count(Customer.id)))).scalar_one()
            total_accounts = (await session.execute(select(func.count(VpnAccount.id)))).scalar_one()
            total_orders = (
                await session.execute(
                    select(func.count(Order.id)).where(Order.status.in_(["paid", "provisioned"]))
                )
            ).scalar_one()
            total_revenue = int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(Order.total_tomans), 0)).where(
                            Order.status.in_(["paid", "provisioned"])
                        )
                    )
                ).scalar_one()
            )
            recent_orders = (
                await session.execute(select(Order).order_by(desc(Order.id)).limit(10))
            ).scalars().all()
            recent_notifs = (
                await session.execute(select(NotificationLog).order_by(desc(NotificationLog.id)).limit(10))
            ).scalars().all()
            cust_map = {
                c.id: c for c in (await session.execute(select(Customer))).scalars().all()
            }

        return templates.TemplateResponse(
            request,
            "dashboard.html",
            _ctx(
                request,
                "dashboard",
                stats={
                    "customers": total_customers,
                    "accounts": total_accounts,
                    "orders": total_orders,
                    "revenue": total_revenue,
                },
                recent_orders=recent_orders,
                recent_notifs=recent_notifs,
                cust_map=cust_map,
            ),
        )

    # --- Plans & Custom Plan Pricing ---
    @router.get("/plans", response_class=HTMLResponse)
    async def plans_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir

        factory = get_session_factory()
        async with factory() as session:
            plans = (
                await session.execute(select(Plan).order_by(Plan.sort_order.asc(), Plan.id.asc()))
            ).scalars().all()
            custom_cfg = await session.get(CustomPlanConfig, 1)

        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        pg_groups = await pg.get_groups()
        pg_templates = await pg.get_user_templates()
        custom_selected_groups = set(
            PasarGuardClient.parse_group_ids(custom_cfg.default_group_ids if custom_cfg else "")
        )

        return templates.TemplateResponse(
            request,
            "plans.html",
            _ctx(
                request,
                "plans",
                plans=plans,
                custom_cfg=custom_cfg,
                pg_groups=pg_groups,
                pg_templates=pg_templates,
                custom_selected_groups=custom_selected_groups,
            ),
        )

    @router.post("/plans/create")
    async def create_plan(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir

        form = await request.form()
        title = str(form.get("title") or "").strip()
        data_limit_gb = int(form.get("data_limit_gb") or 30)
        duration_days = int(form.get("duration_days") or 30)
        price_tomans = int(form.get("price_tomans") or 100000)
        sort_order = int(form.get("sort_order") or 0)
        tpl_raw = str(form.get("pasarguard_template_id") or "").strip()
        tpl_id = int(tpl_raw) if tpl_raw.isdigit() else None

        checked_groups = [str(g).strip() for g in form.getlist("group_ids") if str(g).strip().isdigit()]
        manual_groups = str(form.get("pasarguard_group_ids") or "").strip()
        group_ids_str = ",".join(checked_groups) if checked_groups else manual_groups

        factory = get_session_factory()
        async with factory() as session:
            session.add(
                Plan(
                    title=title,
                    data_limit_gb=data_limit_gb,
                    duration_days=duration_days,
                    price_tomans=price_tomans,
                    pasarguard_group_ids=group_ids_str,
                    pasarguard_template_id=tpl_id,
                    sort_order=sort_order,
                    is_active=True,
                )
            )
            await session.commit()
        return _reply(request, "/plans", msg="پلن جدید اضافه شد", refresh=True)

    @router.post("/plans/{plan_id}/edit")
    async def edit_plan(request: Request, plan_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        form = await request.form()
        checked_groups = [str(g).strip() for g in form.getlist("group_ids") if str(g).strip().isdigit()]
        manual_groups = str(form.get("pasarguard_group_ids") or "").strip()
        group_ids_str = ",".join(checked_groups) if checked_groups else manual_groups

        factory = get_session_factory()
        async with factory() as session:
            p = await session.get(Plan, plan_id)
            if p:
                p.title = str(form.get("title") or p.title).strip()
                p.data_limit_gb = int(form.get("data_limit_gb") or p.data_limit_gb)
                p.duration_days = int(form.get("duration_days") or p.duration_days)
                p.price_tomans = int(form.get("price_tomans") or p.price_tomans)
                p.pasarguard_group_ids = group_ids_str
                await session.commit()
        return _reply(request, "/plans", msg="تغییرات پلن ذخیره شد", refresh=False)

    @router.post("/plans/{plan_id}/toggle")
    async def toggle_plan(request: Request, plan_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            p = await session.get(Plan, plan_id)
            if p:
                p.is_active = not p.is_active
                await session.commit()
        return _reply(request, "/plans", msg="وضعیت پلن تغییر کرد", refresh=True)

    @router.post("/plans/{plan_id}/delete")
    async def delete_plan(request: Request, plan_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            p = await session.get(Plan, plan_id)
            if p:
                await session.delete(p)
                await session.commit()
        return _reply(request, "/plans", msg="پلن حذف شد", refresh=True)

    @router.post("/plans/custom")
    async def update_custom_plan(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        form = await request.form()
        checked_groups = [str(g).strip() for g in form.getlist("group_ids") if str(g).strip().isdigit()]
        manual_groups = str(form.get("default_group_ids") or "").strip()
        group_ids_str = ",".join(checked_groups) if checked_groups else manual_groups

        factory = get_session_factory()
        async with factory() as session:
            cfg = await session.get(CustomPlanConfig, 1)
            if cfg is None:
                cfg = CustomPlanConfig(id=1)
                session.add(cfg)
            cfg.enabled = form.get("enabled") == "on"
            cfg.price_per_gb = max(0, int(form.get("price_per_gb") or 15000))
            cfg.price_per_day = max(0, int(form.get("price_per_day") or 3000))
            cfg.base_price = max(0, int(form.get("base_price") or 0))
            cfg.min_gb = max(1, int(form.get("min_gb") or 5))
            cfg.max_gb = max(cfg.min_gb, int(form.get("max_gb") or 500))
            cfg.min_days = max(1, int(form.get("min_days") or 7))
            cfg.max_days = max(cfg.min_days, int(form.get("max_days") or 365))
            cfg.default_group_ids = group_ids_str
            await session.commit()
        return _reply(request, "/plans", msg="تعرفه و گروه‌های پلن دلخواه ذخیره شد", refresh=False)

    @router.post("/plans/import-pasarguard")
    async def import_pasarguard_templates(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        pg = PasarGuardClient()
        tpls = await pg.get_user_templates()
        if not tpls:
            return _reply(request, "/plans", err="قالبی از پاسارگارد دریافت نشد یا اتصال برقرار نیست")
        factory = get_session_factory()
        added = 0
        async with factory() as session:
            for t in tpls:
                tid = t.get("id")
                existing = (
                    await session.execute(select(Plan).where(Plan.pasarguard_template_id == tid))
                ).scalar_one_or_none()
                if existing:
                    continue
                gb = int((t.get("data_limit") or 0) // (1024 ** 3))
                days = max(1, int((t.get("expire_duration") or 2592000) // 86400))
                gids = ",".join(str(g) for g in (t.get("group_ids") or []))
                session.add(
                    Plan(
                        title=t.get("name") or f"Template #{tid}",
                        data_limit_gb=gb,
                        duration_days=days,
                        price_tomans=100000,
                        pasarguard_template_id=tid,
                        pasarguard_group_ids=gids,
                        is_active=False,  # Inactive until admin sets price
                    )
                )
                added += 1
            await session.commit()
        return _reply(
            request,
            "/plans",
            msg=f"{added} قالب از پاسارگارد ایمپورت شد (قیمت را تنظیم و فعال کنید)",
            refresh=True,
        )

    # --- Customers & Pre-Seed / Root Users ---
    @router.get("/customers", response_class=HTMLResponse)
    async def customers_page(request: Request, q: str = ""):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Customer).order_by(desc(Customer.id))
            if q.strip():
                like = f"%{q.strip()}%"
                stmt = stmt.where(
                    or_(
                        Customer.full_name.ilike(like),
                        Customer.mobile.ilike(like),
                        Customer.telegram_username.ilike(like),
                    )
                )
            customers = (await session.execute(stmt.limit(200))).scalars().all()
            all_custs = {c.id: c for c in (await session.execute(select(Customer))).scalars().all()}
            accounts = (await session.execute(select(VpnAccount))).scalars().all()
            acc_by_cust: dict[int, list[VpnAccount]] = {}
            for a in accounts:
                acc_by_cust.setdefault(a.customer_id, []).append(a)

        return templates.TemplateResponse(
            request,
            "customers.html",
            _ctx(
                request,
                "customers",
                customers=customers,
                all_custs=all_custs,
                acc_by_cust=acc_by_cust,
                q=q,
            ),
        )

    @router.post("/customers/add")
    async def add_customer(
        request: Request,
        full_name: str = Form(""),
        mobile: str = Form(""),
        telegram_id: str = Form(""),
        referrer_mobile: str = Form(""),
        is_root: Optional[str] = Form(None),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir

        tg_clean = telegram_id.strip()
        tg_int = int(tg_clean) if tg_clean.isdigit() else None
        norm = normalize_mobile(mobile) if mobile.strip() else None

        if not norm and tg_int is None:
            return _reply(request, "/customers", err="حداقل شماره موبایل یا آیدی عددی تلگرام را وارد کنید")

        factory = get_session_factory()
        async with factory() as session:
            if norm:
                exists = (
                    await session.execute(select(Customer).where(Customer.mobile == norm))
                ).scalar_one_or_none()
                if exists:
                    return _reply(request, "/customers", err="این شماره موبایل قبلاً ثبت شده است")
            if tg_int is not None:
                exists_tg = (
                    await session.execute(select(Customer).where(Customer.telegram_id == tg_int))
                ).scalar_one_or_none()
                if exists_tg:
                    exists_tg.is_approved = True
                    exists_tg.is_banned = False
                    await session.commit()
                    return _reply(request, "/customers", msg="کاربر با آیدی عددی تایید شد", refresh=True)

            ref_id = None
            if referrer_mobile.strip():
                ref = await find_referrer_by_mobile(session, referrer_mobile)
                if not ref:
                    return _reply(request, "/customers", err="شماره معرف یافت نشد")
                ref_id = ref.id

            session.add(
                Customer(
                    telegram_id=tg_int,
                    full_name=full_name.strip(),
                    mobile=norm,
                    referred_by_id=ref_id,
                    is_root=(is_root == "on") or (ref_id is None),
                    is_approved=True,
                    referral_code=generate_referral_code(),
                )
            )
            await session.commit()
        return _reply(request, "/customers", msg="کاربر با موفقیت ثبت شد", refresh=True)

    @router.post("/customers/{cust_id}/link-vpn")
    async def admin_link_vpn(
        request: Request,
        cust_id: int,
        pasarguard_username: str = Form(...),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        uname = pasarguard_username.strip()
        if not uname:
            return _reply(request, "/customers", err="یوزرنیم خالی است")

        # Verify the user actually exists on PasarGuard before linking
        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        try:
            user_data = await pg.get_user(uname)
        except Exception as exc:
            return _reply(request, "/customers", err=f"خطا در استعلام از پاسارگارد: {str(exc)[:100]}")

        if not user_data:
            return _reply(request, "/customers", err=f"کاربری با نام «{uname}» در پنل پاسارگارد وجود ندارد!")

        factory = get_session_factory()
        async with factory() as session:
            existing = (
                await session.execute(select(VpnAccount).where(VpnAccount.pasarguard_username == uname))
            ).scalar_one_or_none()
            if existing:
                existing.customer_id = cust_id
                existing.last_status = str(user_data.get("status") or "")
                existing.last_expire = str(user_data.get("expire") or "")
                existing.last_data_limit = user_data.get("data_limit")
                existing.last_used_traffic = user_data.get("used_traffic")
                existing.had_next_plan = isinstance(user_data.get("next_plan"), dict) and bool(user_data.get("next_plan"))
            else:
                session.add(
                    VpnAccount(
                        customer_id=cust_id,
                        pasarguard_username=uname,
                        last_status=str(user_data.get("status") or ""),
                        last_expire=str(user_data.get("expire") or ""),
                        last_data_limit=user_data.get("data_limit"),
                        last_used_traffic=user_data.get("used_traffic"),
                        had_next_plan=isinstance(user_data.get("next_plan"), dict) and bool(user_data.get("next_plan")),
                    )
                )
            await session.commit()
        return _reply(request, "/customers", msg=f"سرویس {uname} تایید و متصل شد", refresh=True)

    @router.post("/customers/{cust_id}/unlink-vpn/{acc_id}")
    async def admin_unlink_vpn(request: Request, cust_id: int, acc_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            acc = await session.get(VpnAccount, acc_id)
            if acc and acc.customer_id == cust_id:
                uname = acc.pasarguard_username
                await session.delete(acc)
                await session.commit()
                return _reply(request, "/customers", msg=f"اتصال سرویس {uname} از این کاربر حذف شد", refresh=True)
        return _reply(request, "/customers", err="سرویس مورد نظر یافت نشد")

    @router.post("/customers/{cust_id}/wallet")
    async def admin_adjust_wallet(
        request: Request,
        cust_id: int,
        wallet_balance: int = Form(...),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        new_balance = max(0, wallet_balance)
        tg_id_to_notify = None
        diff = 0
        factory = get_session_factory()
        async with factory() as session:
            c = await session.get(Customer, cust_id)
            if c:
                old_balance = int(c.wallet_balance or 0)
                diff = new_balance - old_balance
                c.wallet_balance = new_balance
                tg_id_to_notify = c.telegram_id
                await session.commit()

        bot = getattr(request.app.state, "bot", None)
        if bot and tg_id_to_notify and diff != 0:
            try:
                if diff > 0:
                    msg = (
                        f"💰 <b>کیف پول شما توسط مدیریت شارژ شد!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"➕ مبلغ واریزی: <b>{format_tomans(diff)}</b>\n"
                        f"💳 موجودی فعلی کیف پول: <b>{format_tomans(new_balance)}</b>\n\n"
                        f"💡 می‌توانید همین الان از این اعتبار برای خرید یا تمدید سرویس استفاده کنید."
                    )
                else:
                    msg = (
                        f"💳 <b>تغییر موجودی کیف پول</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"➖ مبلغ کسرشده: <b>{format_tomans(abs(diff))}</b>\n"
                        f"💳 موجودی فعلی کیف پول: <b>{format_tomans(new_balance)}</b>"
                    )
                await bot.send_message(tg_id_to_notify, msg, parse_mode="HTML")
            except Exception as exc:
                logger.warning("Failed sending wallet notification to %s: %s", tg_id_to_notify, exc)

        return _reply(request, "/customers", msg="کیف پول بروزرسانی و به کاربر اطلاع داده شد", refresh=False)

    @router.post("/customers/{cust_id}/ban")
    async def admin_toggle_ban(request: Request, cust_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            c = await session.get(Customer, cust_id)
            if c:
                c.is_banned = not c.is_banned
                await session.commit()
        return _reply(request, "/customers", msg="وضعیت کاربر تغییر کرد", refresh=True)

    # --- Referral Tree (درخت معرف‌ها تا نفر اول) ---
    @router.get("/tree", response_class=HTMLResponse)
    async def referral_tree_page(request: Request, lookup: str = ""):
        redir = require_admin_redirect(request)
        if redir:
            return redir

        factory = get_session_factory()
        async with factory() as session:
            tree_roots = await build_referral_tree(session)
            chain = []
            lookup_target = None
            if lookup.strip():
                q = lookup.strip()
                norm = normalize_mobile(q)
                stmt = select(Customer).where(
                    or_(
                        Customer.mobile == (norm or q),
                        Customer.full_name.ilike(f"%{q}%"),
                    )
                )
                lookup_target = (await session.execute(stmt)).scalars().first()
                if lookup_target:
                    chain = await get_ancestry_chain(session, lookup_target.id)

        return templates.TemplateResponse(
            request,
            "tree.html",
            _ctx(
                request,
                "tree",
                tree_roots=tree_roots,
                lookup=lookup,
                lookup_target=lookup_target,
                chain=chain,
            ),
        )

    # --- Orders & Invoices ---
    @router.get("/orders", response_class=HTMLResponse)
    async def orders_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            orders = (
                await session.execute(select(Order).order_by(desc(Order.id)).limit(150))
            ).scalars().all()
            invoices = {
                inv.order_id: inv
                for inv in (await session.execute(select(Invoice))).scalars().all()
            }
            cust_map = {
                c.id: c for c in (await session.execute(select(Customer))).scalars().all()
            }

        return templates.TemplateResponse(
            request,
            "orders.html",
            _ctx(request, "orders", orders=orders, invoices=invoices, cust_map=cust_map),
        )

    @router.post("/orders/{order_id}/retry")
    async def retry_order(request: Request, order_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            order = await session.get(Order, order_id)
            if not order:
                return RedirectResponse(url=f"{prefix}/orders?err=سفارش+یافت+نشد", status_code=303)
            inv = (
                await session.execute(select(Invoice).where(Invoice.order_id == order.id))
            ).scalar_one_or_none()
            bot = getattr(request.app.state, "bot", None)
            ok, msg = await fulfill_paid_order(session, order, inv, bot=bot)
        if ok:
            return _reply(request, "/orders", msg="سفارش با موفقیت فعال شد", refresh=True)
        return _reply(request, "/orders", err=msg[:120])

    @router.post("/orders/{order_id}/verify")
    async def verify_order_gateway(request: Request, order_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            inv = (
                await session.execute(select(Invoice).where(Invoice.order_id == order_id))
            ).scalar_one_or_none()
            if not inv:
                return _reply(request, "/orders", err="فاکتور این سفارش یافت نشد")
            bot = getattr(request.app.state, "bot", None)
            pg = getattr(request.app.state, "pg_client", None)
            novino = getattr(request.app.state, "novino_client", None)
            ok, msg = await verify_and_fulfill_pending_invoice(
                session, inv, novino_client=novino, pg_client=pg, bot=bot
            )
        if ok:
            return _reply(request, "/orders", msg=msg, refresh=True)
        return _reply(request, "/orders", err=msg[:140])

    # --- Backup & Restore ---
    @router.get("/backup", response_class=HTMLResponse)
    async def backup_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            cfg = await get_all_settings(session)
        backup_dir = get_settings().sqlite_file_path.parent / "backups"
        files = []
        if backup_dir.exists():
            for f in sorted(backup_dir.glob("*.db.gz"), reverse=True)[:20]:
                files.append({"name": f.name, "size_kb": round(f.stat().st_size / 1024, 1)})
        return templates.TemplateResponse(
            request,
            "backup.html",
            _ctx(request, "backup", cfg=cfg, files=files, backup_chat_id=get_settings().backup_chat_id),
        )

    @router.get("/backup/download")
    async def download_backup(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        gz_path = await create_backup_file(prefix="manual_download")
        return FileResponse(path=str(gz_path), filename=gz_path.name, media_type="application/gzip")

    @router.post("/backup/send-telegram")
    async def backup_send_tg(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        bot = getattr(request.app.state, "bot", None)
        ok, msg = await send_backup_to_telegram(bot, reason="بکاپ دستی از پنل ادمین")
        if ok:
            return _reply(request, "/backup", msg=msg, refresh=True)
        return _reply(request, "/backup", err=msg)

    @router.post("/backup/restore")
    async def backup_restore(request: Request, file: UploadFile = File(...)):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        raw = await file.read()
        ok, msg = await restore_from_bytes(raw, filename=file.filename or "backup.db.gz")
        if ok:
            return _reply(request, "/backup", msg=msg, refresh=True)
        return _reply(request, "/backup", err=msg)

    # --- Settings & Manual Monitor Trigger ---
    @router.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            cfg = await get_all_settings(session)
        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        pg_groups = await pg.get_groups()
        free_test_selected_groups = set(
            PasarGuardClient.parse_group_ids(cfg.get("free_test_group_ids", ""))
        )
        return templates.TemplateResponse(
            request,
            "settings.html",
            _ctx(
                request,
                "settings",
                cfg=cfg,
                env=get_settings(),
                pg_groups=pg_groups,
                free_test_selected_groups=free_test_selected_groups,
            ),
        )

    @router.post("/settings")
    async def save_settings(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        form = await request.form()
        checked_ft = [str(g).strip() for g in form.getlist("free_test_group_ids_cb") if str(g).strip().isdigit()]
        manual_ft = str(form.get("free_test_group_ids") or "").strip()
        ft_groups_str = ",".join(checked_ft) if checked_ft else manual_ft

        factory = get_session_factory()
        async with factory() as session:
            updates = {
                "brand_name": str(form.get("brand_name") or "پینترا نت (Pintra)").strip(),
                "welcome_text": str(form.get("welcome_text") or "").strip(),
                "support_text": str(form.get("support_text") or "").strip(),
                "guide_text": str(form.get("guide_text") or "").strip(),
                "invite_only_enabled": "true" if form.get("invite_only_enabled") == "on" else "false",
                "referral_reward_tomans": str(form.get("referral_reward_tomans") or "20000").strip(),
                "free_test_enabled": "true" if form.get("free_test_enabled") == "on" else "false",
                "free_test_gb": str(form.get("free_test_gb") or "1").strip(),
                "free_test_hours": str(form.get("free_test_hours") or "24").strip(),
                "free_test_group_ids": ft_groups_str,
                "backup_enabled": "true" if form.get("backup_enabled") == "on" else "false",
                "backup_hour": str(form.get("backup_hour") or "3").strip(),
                "backup_minute": str(form.get("backup_minute") or "0").strip(),
                "alerts_enabled": "true" if form.get("alerts_enabled") == "on" else "false",
                "alert_traffic_mb_thresholds": str(form.get("alert_traffic_mb_thresholds") or "1024,500,300").strip(),
                "alert_days_thresholds": str(form.get("alert_days_thresholds") or "3,1").strip(),
            }
            for k, v in updates.items():
                await set_setting(session, k, v)
        return _reply(request, "/settings", msg="تنظیمات با موفقیت ذخیره شد", refresh=False)

    @router.post("/monitor/run")
    async def run_monitor_now(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        bot = getattr(request.app.state, "bot", None)
        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        factory = get_session_factory()
        async with factory() as session:
            count = await check_all_accounts_for_next_plan(session, pg, bot=bot)
        return _reply(request, "", msg=f"بررسی انجام شد ({count} نوتیف ارسال شد)", refresh=True)

    # --- Messaging (Single & Broadcast) ---
    @router.get("/api/customers/search")
    async def api_search_customers(request: Request, q: str = ""):
        if require_admin_redirect(request):
            return JSONResponse({"items": []}, status_code=401)
        term = q.strip()
        factory = get_session_factory()
        async with factory() as session:
            stmt = (
                select(Customer)
                .where(
                    Customer.telegram_id.is_not(None),
                    Customer.is_approved.is_(True),
                    Customer.is_banned.is_(False),
                )
                .order_by(desc(Customer.id))
            )
            if term:
                like = f"%{term}%"
                vpn_cids = (
                    await session.execute(
                        select(VpnAccount.customer_id).where(
                            VpnAccount.pasarguard_username.ilike(like)
                        )
                    )
                ).scalars().all()
                conds = [
                    Customer.full_name.ilike(like),
                    Customer.mobile.ilike(like),
                    Customer.telegram_username.ilike(like),
                ]
                if term.isdigit():
                    conds.append(Customer.telegram_id == int(term))
                if vpn_cids:
                    conds.append(Customer.id.in_(vpn_cids))
                stmt = stmt.where(or_(*conds))

            rows = (await session.execute(stmt.limit(15))).scalars().all()
            cids = [c.id for c in rows]
            vpn_map: dict[int, list[str]] = {}
            if cids:
                accs = (
                    await session.execute(
                        select(VpnAccount).where(VpnAccount.customer_id.in_(cids))
                    )
                ).scalars().all()
                for a in accs:
                    vpn_map.setdefault(a.customer_id, []).append(a.pasarguard_username)

        items = [
            {
                "id": c.id,
                "full_name": c.full_name or "بدون نام",
                "mobile": c.mobile or "—",
                "telegram_id": c.telegram_id,
                "vpns": vpn_map.get(c.id, []),
            }
            for c in rows
        ]
        return JSONResponse({"items": items})

    @router.get("/messages", response_class=HTMLResponse)
    async def messages_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            tg_count = (
                await session.execute(
                    select(func.count(Customer.id)).where(
                        Customer.telegram_id.is_not(None),
                        Customer.is_approved.is_(True),
                        Customer.is_banned.is_(False),
                    )
                )
            ).scalar_one()
        return templates.TemplateResponse(
            request,
            "messages.html",
            _ctx(request, "messages", tg_count=tg_count),
        )

    @router.post("/messages/send")
    async def send_admin_message(
        request: Request,
        target: str = Form("all"),
        text: str = Form(...),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        msg_text = text.strip()
        if not msg_text:
            return _reply(request, "/messages", err="متن پیام نمی‌تواند خالی باشد")
        bot = getattr(request.app.state, "bot", None)
        if bot is None:
            return _reply(request, "/messages", err="ربات تلگرام فعال نیست")

        factory = get_session_factory()
        async with factory() as session:
            if target == "all":
                recipients = (
                    await session.execute(
                        select(Customer).where(
                            Customer.telegram_id.is_not(None),
                            Customer.is_approved.is_(True),
                            Customer.is_banned.is_(False),
                        )
                    )
                ).scalars().all()
            elif target.isdigit():
                c = await session.get(Customer, int(target))
                recipients = [c] if (c and c.telegram_id) else []
            else:
                recipients = []

        if not recipients:
            return _reply(request, "/messages", err="هیچ کاربر دارای تلگرام برای ارسال یافت نشد")

        sent = 0
        failed = 0
        for c in recipients:
            try:
                await bot.send_message(c.telegram_id, msg_text, parse_mode="HTML")
                sent += 1
            except Exception as exc:
                logger.warning("Admin broadcast failed for tg=%s: %s", c.telegram_id, exc)
                failed += 1
            if len(recipients) > 1:
                await asyncio.sleep(0.05)

        if sent == 0:
            return _reply(request, "/messages", err=f"ارسال ناموفق بود ({failed} خطا)")
        summary = f"پیام با موفقیت به {sent} کاربر ارسال شد"
        if failed:
            summary += f" ({failed} ناموفق)"
        return _reply(request, "/messages", msg=summary, refresh=False)

    # --- Bulk User Creation & QR Sender ---
    @router.get("/api/bulk/recipients/search")
    async def api_bulk_recipients_search(request: Request, q: str = ""):
        if require_admin_redirect(request):
            return JSONResponse({"items": []}, status_code=401)
        term = q.strip()
        factory = get_session_factory()
        items = []
        seen_tg: set[int] = set()
        async with factory() as session:
            # 1. Saved BulkRecipients first
            r_stmt = select(BulkRecipient).order_by(desc(BulkRecipient.id))
            if term:
                like = f"%{term}%"
                conds = [
                    BulkRecipient.name.ilike(like),
                    BulkRecipient.telegram_username.ilike(like),
                    BulkRecipient.note.ilike(like),
                ]
                if term.isdigit():
                    conds.append(BulkRecipient.telegram_id == int(term))
                r_stmt = r_stmt.where(or_(*conds))
            for r in (await session.execute(r_stmt.limit(10))).scalars().all():
                seen_tg.add(r.telegram_id)
                items.append({
                    "chat_id": r.telegram_id,
                    "name": r.name,
                    "sub": f"@{r.telegram_username}" if r.telegram_username else (r.note or "گیرنده ذخیره‌شده"),
                    "kind": "saved",
                })

            # 2. Also search registered Telegram customers
            c_stmt = select(Customer).where(Customer.telegram_id.is_not(None)).order_by(desc(Customer.id))
            if term:
                like = f"%{term}%"
                conds = [
                    Customer.full_name.ilike(like),
                    Customer.mobile.ilike(like),
                    Customer.telegram_username.ilike(like),
                ]
                if term.isdigit():
                    conds.append(Customer.telegram_id == int(term))
                c_stmt = c_stmt.where(or_(*conds))
            for c in (await session.execute(c_stmt.limit(10))).scalars().all():
                if c.telegram_id and c.telegram_id not in seen_tg:
                    seen_tg.add(c.telegram_id)
                    items.append({
                        "chat_id": c.telegram_id,
                        "name": c.full_name or f"User {c.telegram_id}",
                        "sub": c.mobile or (f"@{c.telegram_username}" if c.telegram_username else "مشتری ربات"),
                        "kind": "customer",
                    })
        return JSONResponse({"items": items[:15]})

    @router.get("/bulk", response_class=HTMLResponse)
    async def bulk_page(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        pg_templates = await pg.get_user_templates()
        pg_groups = await pg.get_groups()

        # Normalize template metadata for JS auto-fill
        norm_templates = []
        for t in pg_templates:
            gb = int((t.get("data_limit") or 0) // (1024 ** 3))
            days = max(1, int((t.get("expire_duration") or 2592000) // 86400))
            gids = ",".join(str(g) for g in (t.get("group_ids") or []))
            norm_templates.append({
                "id": t.get("id"),
                "name": t.get("name") or f"Template #{t.get('id')}",
                "prefix": t.get("username_prefix") or "",
                "gb": gb,
                "days": days,
                "group_ids": gids,
            })

        factory = get_session_factory()
        async with factory() as session:
            sender_bots = (await session.execute(select(SenderBot).order_by(desc(SenderBot.id)))).scalars().all()
            recipients = (await session.execute(select(BulkRecipient).order_by(desc(BulkRecipient.id)))).scalars().all()
            batches = (await session.execute(select(BulkBatch).order_by(desc(BulkBatch.id)).limit(30))).scalars().all()

        return templates.TemplateResponse(
            request,
            "bulk.html",
            _ctx(
                request,
                "bulk",
                pg_templates=norm_templates,
                pg_groups=pg_groups,
                sender_bots=sender_bots,
                recipients=recipients,
                batches=batches,
            ),
        )

    @router.post("/bulk/create")
    async def bulk_create_submit(request: Request):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        form = await request.form()
        template_name = str(form.get("template_name") or "").strip()
        prefix = str(form.get("prefix") or "").strip()
        base_username = str(form.get("base_username") or "").strip()
        start_number = int(form.get("start_number") or 1)
        count = max(1, min(int(form.get("count") or 1), 200))
        data_limit_gb = max(0, int(form.get("data_limit_gb") or 0))
        duration_days = max(1, int(form.get("duration_days") or 30))
        status_mode = str(form.get("status_mode") or "on_hold").strip()
        if status_mode not in ("on_hold", "active"):
            status_mode = "on_hold"
        note = str(form.get("note") or "").strip()

        checked_groups = [int(g) for g in form.getlist("group_ids") if str(g).strip().isdigit()]
        manual_groups = PasarGuardClient.parse_group_ids(str(form.get("group_ids_text") or ""))
        group_ids = checked_groups or manual_groups

        raw_chat = str(form.get("recipient_chat_id") or "").strip()
        recipient_chat_id = int(raw_chat) if raw_chat.lstrip("-").isdigit() else None
        recipient_name = str(form.get("recipient_name") or "").strip()
        raw_sb = str(form.get("sender_bot_id") or "").strip()
        sender_bot_id = int(raw_sb) if raw_sb.isdigit() else None

        if not prefix and not base_username:
            return _reply(request, "/bulk", err="حداقل پیشوند یا نام پایه (Base Username) را وارد کنید")

        pg = getattr(request.app.state, "pg_client", None) or PasarGuardClient()
        main_bot = getattr(request.app.state, "bot", None)
        factory = get_session_factory()
        async with factory() as session:
            res = await execute_bulk_create_and_send(
                session,
                pg,
                template_name=template_name,
                prefix=prefix,
                base_username=base_username,
                start_number=start_number,
                count=count,
                data_limit_gb=data_limit_gb,
                duration_days=duration_days,
                group_ids=group_ids,
                status_mode=status_mode,
                note=note,
                recipient_chat_id=recipient_chat_id,
                recipient_name=recipient_name or (str(recipient_chat_id) if recipient_chat_id else ""),
                sender_bot_id=sender_bot_id,
                main_bot=main_bot,
            )

        if not res.created_items:
            err_msg = res.errors[0] if res.errors else "هیچ کاربری ساخته نشد"
            return _reply(request, "/bulk", err=f"خطا در ساخت بالک: {err_msg}")

        msg = f"{len(res.created_items)} کاربر ساخته شد"
        if recipient_chat_id:
            msg += f" | {res.sent_count} کد QR ارسال شد"
        if res.errors or res.send_errors:
            msg += f" (خطا: {len(res.errors) + len(res.send_errors)})"
        return _reply(request, "/bulk", msg=msg, refresh=True)

    @router.post("/bulk/sender-bots/add")
    async def bulk_add_sender_bot(
        request: Request,
        name: str = Form(...),
        token: str = Form(...),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        if ":" not in token.strip():
            return _reply(request, "/bulk", err="فرمت توکن ربات تلگرام معتبر نیست")
        factory = get_session_factory()
        async with factory() as session:
            session.add(SenderBot(name=name.strip(), token=token.strip()))
            await session.commit()
        return _reply(request, "/bulk", msg="ربات فرستنده اضافه شد", refresh=True)

    @router.post("/bulk/sender-bots/{sb_id}/delete")
    async def bulk_delete_sender_bot(request: Request, sb_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            sb = await session.get(SenderBot, sb_id)
            if sb:
                await session.delete(sb)
                await session.commit()
        return _reply(request, "/bulk", msg="ربات فرستنده حذف شد", refresh=True)

    @router.post("/bulk/recipients/add")
    async def bulk_add_recipient(
        request: Request,
        name: str = Form(...),
        telegram_id: str = Form(...),
        telegram_username: str = Form(""),
        note: str = Form(""),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        raw = telegram_id.strip()
        if not raw.lstrip("-").isdigit():
            return _reply(request, "/bulk", err="آیدی عددی تلگرام معتبر نیست")
        tg_int = int(raw)
        factory = get_session_factory()
        async with factory() as session:
            existing = (
                await session.execute(select(BulkRecipient).where(BulkRecipient.telegram_id == tg_int))
            ).scalar_one_or_none()
            if existing:
                existing.name = name.strip()
                existing.telegram_username = telegram_username.strip().lstrip("@")
                existing.note = note.strip()
            else:
                session.add(
                    BulkRecipient(
                        name=name.strip(),
                        telegram_id=tg_int,
                        telegram_username=telegram_username.strip().lstrip("@"),
                        note=note.strip(),
                    )
                )
            await session.commit()
        return _reply(request, "/bulk", msg="گیرنده ذخیره شد", refresh=True)

    @router.post("/bulk/recipients/{rec_id}/delete")
    async def bulk_delete_recipient(request: Request, rec_id: int):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        factory = get_session_factory()
        async with factory() as session:
            r = await session.get(BulkRecipient, rec_id)
            if r:
                await session.delete(r)
                await session.commit()
        return _reply(request, "/bulk", msg="گیرنده حذف شد", refresh=True)

    @router.post("/bulk/batches/{batch_id}/resend")
    async def bulk_resend_batch(
        request: Request,
        batch_id: int,
        recipient_chat_id: str = Form(""),
        sender_bot_id: str = Form(""),
    ):
        redir = require_admin_redirect(request)
        if redir:
            return redir
        import json as _json
        factory = get_session_factory()
        async with factory() as session:
            batch = await session.get(BulkBatch, batch_id)
            if not batch:
                return _reply(request, "/bulk", err="دسته مورد نظر یافت نشد")
            chat_id = (
                int(recipient_chat_id.strip())
                if recipient_chat_id.strip().lstrip("-").isdigit()
                else batch.recipient_chat_id
            )
            if not chat_id:
                return _reply(request, "/bulk", err="گیرنده برای ارسال مجدد مشخص نیست")
            sb_id = int(sender_bot_id.strip()) if sender_bot_id.strip().isdigit() else None
            sender_name, sender_token, existing_bot = await resolve_sender_bot(
                session, sb_id, main_bot=getattr(request.app.state, "bot", None)
            )
            items = _json.loads(batch.links_json or "[]")
            plan_label = f"{batch.data_limit_gb}GB" if batch.data_limit_gb > 0 else (batch.template_name or "Plan")
            sent, errs = await send_qr_items_with_bot(
                bot_token=sender_token,
                chat_id=chat_id,
                items=items,
                plan_label=plan_label,
                existing_bot=existing_bot,
            )
            batch.sent_count = sent
            batch.recipient_chat_id = chat_id
            batch.sender_bot_name = sender_name
            await session.commit()
        if sent == 0:
            return _reply(request, "/bulk", err=errs[0] if errs else "ارسال ناموفق بود")
        return _reply(request, "/bulk", msg=f"{sent} کد QR مجدداً ارسال شد", refresh=True)

    return router
