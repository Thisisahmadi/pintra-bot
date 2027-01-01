from __future__ import annotations

import io
import logging
import secrets

import qrcode
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import desc, func, select

from app.bot.handlers.onboarding import ensure_approved_or_start_onboarding, get_customer_by_tg
from app.bot.keyboards import (
    BTN_ACCOUNT,
    BTN_ADMIN_MENU,
    BTN_CANCEL,
    BTN_FREE_CREDIT,
    BTN_FREE_TEST,
    BTN_GUIDE,
    BTN_HISTORY,
    BTN_SERVICES,
    BTN_SUPPORT,
    BTN_WALLET,
    BTN_WEB_PANEL,
    account_inline_keyboard,
    cancel_keyboard,
    guide_platforms_keyboard,
    main_menu_keyboard,
    payment_link_keyboard,
    service_actions_keyboard,
    wallet_inline_keyboard,
)
from app.bot.states import AdminAddUserStates, AdminBulkStates, LinkAccountStates, WalletTopupStates
from app.config import get_settings
from app.db.database import get_session_factory, get_setting
from app.db.models import BulkBatch, BulkRecipient, Customer, Invoice, Order, SenderBot, VpnAccount
from app.services.backup import send_backup_to_telegram
from app.services.bulk import execute_bulk_create_and_send, generate_bulk_usernames
from app.services.orders import (
    create_order_and_payment,
    format_invoice_text,
    order_type_label,
    verify_and_fulfill_pending_invoice,
)
from app.services.pasarguard import PasarGuardClient
from app.utils import (
    format_bytes_gb,
    format_tomans,
    generate_referral_code,
    hash_password,
    normalize_digits,
    to_jalali_str,
    ts_to_jalali_str,
)
from app.web.auth import create_magic_login_token

logger = logging.getLogger(__name__)
router = Router(name="menu")


@router.message(F.text == BTN_CANCEL)
async def handle_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    is_admin = bool(message.from_user and message.from_user.id in get_settings().admin_ids)
    await message.answer("عملیات لغو شد.", reply_markup=main_menu_keyboard(is_admin=is_admin))


@router.message(F.text == BTN_ACCOUNT)
async def show_account(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return

    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, customer.id)
        assert cust is not None
        ref_str = "ریشه (نفر اول)" if cust.is_root else "—"
        if cust.referred_by_id:
            ref = await session.get(Customer, cust.referred_by_id)
            if ref:
                ref_str = f"{ref.full_name} (<code>{ref.mobile or '-'}</code>)"

        acc_count = (
            await session.execute(
                select(func.count(VpnAccount.id)).where(VpnAccount.customer_id == cust.id)
            )
        ).scalar_one()
        ord_count = (
            await session.execute(
                select(func.count(Order.id)).where(
                    Order.customer_id == cust.id, Order.status.in_(["paid", "provisioned"])
                )
            )
        ).scalar_one()
        direct_refs = (
            await session.execute(
                select(func.count(Customer.id)).where(Customer.referred_by_id == cust.id)
            )
        ).scalar_one()

    text = (
        f"👤 <b>حساب کاربری شما</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🪪 نام و نام خانوادگی: <b>{cust.full_name}</b>\n"
        f"📱 شماره موبایل: <code>{cust.mobile or '-'}</code>\n"
        f"🤝 معرف شما: {ref_str}\n"
        f"👥 افراد دعوت‌شده توسط شما: <b>{direct_refs}</b> نفر\n"
        f"💰 اعتبار کیف پول: <b>{format_tomans(cust.wallet_balance)}</b>\n"
        f"🔋 تعداد سرویس‌های متصل: <b>{acc_count}</b>\n"
        f"🧾 سفارش‌های موفق: <b>{ord_count}</b>\n"
        f"📅 تاریخ عضویت: {to_jalali_str(cust.created_at, with_time=False)}"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=account_inline_keyboard())


def _format_service_card(username: str, user_data: dict | None) -> str:
    if not user_data:
        return (
            f"🔋 سرویس: <code>{username}</code>\n"
            f"⚠️ در حال حاضر اطلاعات این سرویس از سرور پاسارگارد دریافت نشد."
        )
    status_map = {
        "active": "🟢 فعال",
        "limited": "🟠 اتمام حجم",
        "expired": "🔴 منقضی شده",
        "disabled": "⚫ غیرفعال",
        "on_hold": "🟡 آماده شروع (On Hold)",
    }
    st = status_map.get(str(user_data.get("status", "")).lower(), str(user_data.get("status", "—")))
    used = user_data.get("used_traffic") or 0
    limit = user_data.get("data_limit") or 0
    rem = max(0, limit - used) if limit > 0 else None

    return (
        f"🔋 <b>سرویس: <code>{username}</code></b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📡 وضعیت: {st}\n"
        f"📊 مصرف‌شده: {format_bytes_gb(used)}\n"
        f"📦 حجم کل: {format_bytes_gb(limit)}\n"
        f"⏳ حجم باقی‌مانده: {format_bytes_gb(rem) if rem is not None else 'نامحدود'}\n"
        f"📅 تاریخ انقضا: <b>{ts_to_jalali_str(user_data.get('expire'))}</b>"
    )


@router.message(F.text == BTN_SERVICES)
async def show_services(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return

    factory = get_session_factory()
    async with factory() as session:
        accounts = (
            await session.execute(
                select(VpnAccount)
                .where(VpnAccount.customer_id == customer.id)
                .order_by(VpnAccount.id.desc())
            )
        ).scalars().all()

    if not accounts:
        await message.answer(
            "🔋 شما هنوز هیچ سرویس فعالی در ربات ندارید.\n\n"
            "• برای خرید سرویس جدید روی <b>«🛒 خرید سرویس»</b> بزنید.\n"
            "• اگر قبلاً از ما سرویس داشته‌اید، برای اتصال آن به حساب خود با <b>💬 پشتیبانی</b> در ارتباط باشید.",
            parse_mode="HTML",
        )
        return

    pg = PasarGuardClient()
    for acc in accounts:
        user_data = None
        try:
            user_data = await pg.get_user(acc.pasarguard_username)
        except Exception as exc:
            logger.warning("Failed fetching user %s: %s", acc.pasarguard_username, exc)
        await message.answer(
            _format_service_card(acc.pasarguard_username, user_data),
            parse_mode="HTML",
            reply_markup=service_actions_keyboard(acc.pasarguard_username),
        )


@router.callback_query(F.data.startswith("svc_refresh:"))
async def cb_service_refresh(cb: CallbackQuery) -> None:
    username = cb.data.split(":", 1)[1]
    pg = PasarGuardClient()
    user_data = None
    try:
        user_data = await pg.get_user(username)
    except Exception:
        pass
    await cb.message.edit_text(
        _format_service_card(username, user_data),
        parse_mode="HTML",
        reply_markup=service_actions_keyboard(username),
    )
    await cb.answer("وضعیت بروزرسانی شد ✅")


@router.callback_query(F.data.startswith("svc_qr:"))
async def cb_service_qr(cb: CallbackQuery) -> None:
    username = cb.data.split(":", 1)[1]
    pg = PasarGuardClient()
    try:
        user_data = await pg.get_user(username)
    except Exception as exc:
        await cb.answer(f"خطا در ارتباط با سرور: {exc}", show_alert=True)
        return
    if not user_data:
        await cb.answer("سرویس یافت نشد.", show_alert=True)
        return
    sub_url = pg.build_subscription_url(user_data)
    if not sub_url:
        await cb.answer("لینک اشتراک برای این سرویس موجود نیست.", show_alert=True)
        return

    img = qrcode.make(sub_url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    await cb.message.answer_photo(
        photo=BufferedInputFile(buf.getvalue(), filename=f"{username}_qr.png"),
        caption=f"🔗 <b>لینک اشتراک سرویس <code>{username}</code>:</b>\n\n<code>{sub_url}</code>",
        parse_mode="HTML",
    )
    await cb.answer()


@router.callback_query(F.data == "portal_pass")
async def cb_portal_password(cb: CallbackQuery) -> None:
    customer = await get_customer_by_tg(cb.from_user.id)
    if not customer:
        await cb.answer("لطفاً ابتدا /start را بزنید.", show_alert=True)
        return

    new_pass = secrets.token_urlsafe(6)
    factory = get_session_factory()
    async with factory() as session:
        c = await session.get(Customer, customer.id)
        assert c is not None
        c.web_password_hash = hash_password(new_pass)
        await session.commit()

    portal_url = f"{get_settings().public_base_url.rstrip('/')}/portal"
    await cb.message.answer(
        f"🌐 <b>اطلاعات ورود به پنل وب مشتری (بدون نیاز به تلگرام)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🔗 آدرس پنل: {portal_url}\n"
        f"📱 شماره موبایل: <code>{customer.mobile or '-'}</code>\n"
        f"🔑 رمز عبور جدید: <code>{new_pass}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 این اطلاعات را ذخیره کنید تا در صورت قطعی VPN یا تلگرام بتوانید مستقیم از مرورگر خرید یا تمدید کنید.",
        parse_mode="HTML",
    )
    await cb.answer("رمز پنل وب صادر شد ✅")


@router.callback_query(F.data.startswith("history:"))
async def cb_history(cb: CallbackQuery) -> None:
    customer = await get_customer_by_tg(cb.from_user.id)
    if not customer:
        await cb.answer("لطفاً ابتدا /start را بزنید.", show_alert=True)
        return

    page = int(cb.data.split(":")[1] or "0")
    page_size = 6

    factory = get_session_factory()
    async with factory() as session:
        orders = (
            await session.execute(
                select(Order)
                .where(Order.customer_id == customer.id)
                .order_by(desc(Order.id))
                .offset(page * page_size)
                .limit(page_size + 1)
            )
        ).scalars().all()

        has_next = len(orders) > page_size
        orders = orders[:page_size]

        if not orders:
            await cb.message.answer("🧾 تاریخچه سفارش‌ها و فاکتورهای شما خالی است.")
            await cb.answer()
            return

        status_icon = {
            "provisioned": "✅",
            "paid": "🟢",
            "pending": "⏳",
            "provision_failed": "⚠️",
            "cancelled": "❌",
        }
        buttons = []
        lines = ["🧾 <b>تاریخچه سفارش‌ها و فاکتورهای شما:</b>\n"]
        for o in orders:
            inv = (
                await session.execute(select(Invoice).where(Invoice.order_id == o.id))
            ).scalar_one_or_none()
            inv_code = inv.invoice_code if inv else f"ORD-{o.id}"
            ic = status_icon.get(o.status, "•")
            lines.append(
                f"{ic} <code>{inv_code}</code> | {o.plan_title} | {format_tomans(o.total_tomans)} | {to_jalali_str(o.created_at, with_time=False)}"
            )
            buttons.append(
                [InlineKeyboardButton(text=f"{ic} فاکتور {inv_code}", callback_data=f"inv_view:{inv_code}")]
            )

        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="⬅️ صفحه قبل", callback_data=f"history:{page - 1}"))
        if has_next:
            nav_row.append(InlineKeyboardButton(text="صفحه بعد ➡️", callback_data=f"history:{page + 1}"))
        if nav_row:
            buttons.append(nav_row)

    await cb.message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("inv_view:"))
async def cb_invoice_view(cb: CallbackQuery) -> None:
    inv_code = cb.data.split(":", 1)[1]
    customer = await get_customer_by_tg(cb.from_user.id)
    if not customer:
        await cb.answer("دسترسی نامعتبر.", show_alert=True)
        return

    factory = get_session_factory()
    async with factory() as session:
        inv = (
            await session.execute(select(Invoice).where(Invoice.invoice_code == inv_code))
        ).scalar_one_or_none()
        if not inv:
            await cb.answer("فاکتور یافت نشد.", show_alert=True)
            return
        order = await session.get(Order, inv.order_id)
        if not order or order.customer_id != customer.id:
            await cb.answer("دسترسی غیرمجاز.", show_alert=True)
            return
        # If still pending with gateway authority, actively verify with NovinoPay right now
        if inv.status in ("pending", "verification_failed") and inv.authority:
            await verify_and_fulfill_pending_invoice(session, inv, bot=cb.bot)
            await session.refresh(order)
            await session.refresh(inv)
        brand = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
        text = format_invoice_text(order, inv, brand)

    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()


@router.message(F.text == BTN_WEB_PANEL)
async def show_web_panel(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    base = get_settings().public_base_url.rstrip("/")
    magic_token = create_magic_login_token(customer.id)
    magic_url = f"{base}/portal/magic?t={magic_token}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🌐 ورود مستقیم به پنل وب (بدون نیاز به رمز)", url=magic_url)],
            [InlineKeyboardButton(text="🔑 دریافت / تغییر رمز پنل وب", callback_data="portal_pass")],
        ]
    )
    await message.answer(
        f"🌐 <b>پنل وب اختصاصی (قابل نصب روی صفحه اصلی گوشی)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"روی دکمه زیر بزنید تا <b>مستقیم و بدون نیاز به ورود مجدد</b> وارد پنل خود شوید.\n\n"
        f"📲 <i>پس از باز شدن پنل، گزینه «Add to Home Screen / اضافه به صفحه اصلی» را بزنید تا مثل اپلیکیشن همیشه روی گوشی آماده و لاگین بماند.</i>",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(F.text == BTN_WALLET)
async def show_wallet(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, customer.id)
        assert cust is not None
    await message.answer(
        f"💰 <b>کیف پول شما</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💳 موجودی فعلی: <b>{format_tomans(cust.wallet_balance)}</b>\n\n"
        f"💡 هنگام خرید یا تمدید سرویس، موجودی کیف پول به صورت خودکار از مبلغ فاکتور کسر می‌شود.\n"
        f"برای شارژ آنلاین کیف پول یکی از گزینه‌های زیر را انتخاب کنید:",
        parse_mode="HTML",
        reply_markup=wallet_inline_keyboard(),
    )


async def _start_wallet_topup(target_msg: Message, tg_id: int, amount_tomans: int) -> None:
    if amount_tomans < 10_000 or amount_tomans > 50_000_000:
        await target_msg.answer("⚠️ مبلغ شارژ باید بین ۱۰٬۰۰۰ تا ۵۰٬۰۰۰٬۰۰۰ تومان باشد.")
        return

    customer = await get_customer_by_tg(tg_id)
    if not customer or not customer.is_approved:
        await target_msg.answer("لطفاً ابتدا /start را بزنید.")
        return

    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, customer.id)
        assert cust is not None
        order, invoice, req_res = await create_order_and_payment(
            session=session,
            customer=cust,
            order_type="wallet_topup",
            plan_title=f"شارژ کیف پول ({format_tomans(amount_tomans)})",
            data_limit_gb=0,
            duration_days=0,
            total_tomans=amount_tomans,
            use_wallet=False,
        )

    if not req_res or not req_res.success:
        err = req_res.message if req_res else "خطا در اتصال به درگاه پرداخت"
        await target_msg.answer(f"❌ <b>خطا در ایجاد لینک شارژ:</b>\n{err}", parse_mode="HTML")
        return

    await target_msg.answer(
        f"💰 <b>فاکتور شارژ کیف پول ({invoice.invoice_code})</b>\n"
        f"💳 مبلغ: <b>{format_tomans(amount_tomans)}</b>\n\n"
        f"⚠️ <b>توجه مهم:</b> لطفاً پیش از ورود به درگاه پرداخت، <b>فیلترشکن (VPN) خود را خاموش کنید</b>.",
        parse_mode="HTML",
        reply_markup=payment_link_keyboard(req_res.payment_url, invoice.invoice_code),
    )


@router.callback_query(F.data.startswith("wallet_topup:"))
async def cb_wallet_topup(cb: CallbackQuery, state: FSMContext) -> None:
    val = cb.data.split(":", 1)[1]
    if val == "custom":
        await state.set_state(WalletTopupStates.waiting_amount)
        await cb.message.answer(
            "✏️ لطفاً <b>مبلغ شارژ کیف پول به تومان</b> را وارد کنید (مثلاً <code>300000</code>):",
            parse_mode="HTML",
            reply_markup=cancel_keyboard(),
        )
        await cb.answer()
        return
    await _start_wallet_topup(cb.message, cb.from_user.id, int(val))
    await cb.answer()


@router.message(WalletTopupStates.waiting_amount)
async def step_wallet_custom_amount(message: Message, state: FSMContext) -> None:
    raw = normalize_digits((message.text or "").replace(",", "").strip())
    if not raw.isdigit():
        await message.answer("⚠️ لطفاً فقط عدد به تومان وارد کنید (مثلاً 250000):")
        return
    amount = int(raw)
    if amount < 10_000 or amount > 50_000_000:
        await message.answer("⚠️ مبلغ شارژ باید بین ۱۰٬۰۰۰ تا ۵۰٬۰۰۰٬۰۰۰ تومان باشد:")
        return
    await state.clear()
    await _start_wallet_topup(message, message.from_user.id, amount)
    await message.answer("بازگشت به منوی اصلی:", reply_markup=main_menu_keyboard())


@router.message(F.text == BTN_FREE_CREDIT)
async def show_free_credit(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return

    factory = get_session_factory()
    async with factory() as session:
        reward = int(await get_setting(session, "referral_reward_tomans", "20000") or "0")
        direct_refs = (
            await session.execute(
                select(func.count(Customer.id)).where(Customer.referred_by_id == customer.id)
            )
        ).scalar_one()

    await message.answer(
        f"🎁 <b>اعتبار رایگان و دعوت از دوستان</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"از آنجا که ربات به صورت دعوت‌نامه‌ای است، دوستان شما برای ورود نیاز به شماره موبایل شما به عنوان معرف دارند:\n\n"
        f"📱 شماره معرف شما: <code>{customer.mobile or '-'}</code>\n\n"
        f"💰 با اولین خرید هر دوست، مبلغ <b>{format_tomans(reward)}</b> به کیف پول شما اضافه می‌شود.\n"
        f"👥 تعداد دعوت‌شدگان شما تا الان: <b>{direct_refs} نفر</b>\n"
        f"💳 موجودی فعلی کیف پول شما: <b>{format_tomans(customer.wallet_balance)}</b>",
        parse_mode="HTML",
    )


@router.message(F.text == BTN_FREE_TEST)
async def handle_free_test(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return

    factory = get_session_factory()
    async with factory() as session:
        cust = await session.get(Customer, customer.id)
        assert cust is not None
        enabled = (await get_setting(session, "free_test_enabled", "true")).lower() == "true"
        if not enabled:
            await message.answer("⌛ در حال حاضر سرویس تست رایگان غیرفعال است.")
            return
        if cust.used_free_test:
            await message.answer("⚠️ شما قبلاً یک‌بار از سرویس تست رایگان استفاده کرده‌اید.")
            return

        gb = int(await get_setting(session, "free_test_gb", "1") or "1")
        hours = int(await get_setting(session, "free_test_hours", "24") or "24")
        group_ids = PasarGuardClient.parse_group_ids(await get_setting(session, "free_test_group_ids", ""))

        pg = PasarGuardClient()
        username = PasarGuardClient.generate_username("test")
        try:
            user_data = await pg.create_user(
                username=username,
                data_limit_gb=gb,
                duration_days=0,
                duration_hours=hours,
                group_ids=group_ids or None,
                note=f"free_test | tg:{cust.telegram_id} | {cust.mobile}",
            )
        except Exception as exc:
            await message.answer(f"❌ خطا در ساخت سرویس تست: <code>{exc}</code>", parse_mode="HTML")
            return

        cust.used_free_test = True
        session.add(
            VpnAccount(
                customer_id=cust.id,
                pasarguard_username=username,
                last_status=str((user_data or {}).get("status") or "active"),
                last_expire=str((user_data or {}).get("expire") or ""),
                last_data_limit=(user_data or {}).get("data_limit"),
            )
        )
        session.add(
            Order(
                customer_id=cust.id,
                order_type="free_test",
                plan_title=f"تست رایگان ({gb} گیگ / {hours} ساعت)",
                data_limit_gb=gb,
                duration_days=1,
                target_username=username,
                total_tomans=0,
                payable_tomans=0,
                status="provisioned",
            )
        )
        await session.commit()
        sub_url = pg.build_subscription_url(user_data or {})

    await message.answer(
        f"⌛ <b>سرویس تست رایگان شما آماده شد!</b>\n"
        f"👤 نام کاربری: <code>{username}</code>\n"
        f"📊 حجم: {gb} گیگابایت | ⏳ مدت: {hours} ساعت\n\n"
        f"🔗 لینک اشتراک:\n<code>{sub_url}</code>",
        parse_mode="HTML",
    )


@router.message(F.text == BTN_SUPPORT)
async def show_support(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    factory = get_session_factory()
    async with factory() as session:
        text = await get_setting(session, "support_text")
    await message.answer(text, parse_mode="HTML")


@router.message(F.text == BTN_HISTORY)
async def show_history_button(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    factory = get_session_factory()
    async with factory() as session:
        orders = (
            await session.execute(
                select(Order)
                .where(Order.customer_id == customer.id)
                .order_by(desc(Order.id))
                .limit(6)
            )
        ).scalars().all()
        if not orders:
            await message.answer("🧾 تاریخچه سفارش‌ها و فاکتورهای شما خالی است.")
            return
        status_icon = {
            "provisioned": "✅",
            "paid": "🟢",
            "pending": "⏳",
            "provision_failed": "⚠️",
            "cancelled": "❌",
        }
        buttons = []
        lines = ["🧾 <b>تاریخچه سفارش‌ها و فاکتورهای شما:</b>\n"]
        for o in orders:
            inv = (
                await session.execute(select(Invoice).where(Invoice.order_id == o.id))
            ).scalar_one_or_none()
            inv_code = inv.invoice_code if inv else f"ORD-{o.id}"
            ic = status_icon.get(o.status, "•")
            lines.append(
                f"{ic} <code>{inv_code}</code> | {o.plan_title} | {format_tomans(o.total_tomans)} | {to_jalali_str(o.created_at, with_time=False)}"
            )
            buttons.append(
                [InlineKeyboardButton(text=f"{ic} فاکتور {inv_code}", callback_data=f"inv_view:{inv_code}")]
            )
        buttons.append([InlineKeyboardButton(text="صفحه بعد ➡️", callback_data="history:1")])
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.message(F.text == BTN_GUIDE)
async def show_guide(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    factory = get_session_factory()
    async with factory() as session:
        text = await get_setting(session, "guide_text")
    await message.answer(
        f"{text}\n\n👇 سیستم‌عامل خود را برای راهنمای دقیق‌تر انتخاب کنید:",
        parse_mode="HTML",
        reply_markup=guide_platforms_keyboard(),
    )


@router.callback_query(F.data.startswith("guide_os:"))
async def cb_guide_os(cb: CallbackQuery) -> None:
    os_name = cb.data.split(":", 1)[1]
    guides = {
        "android": (
            "📱 <b>راهنمای اتصال اندروید (Android)</b>\n\n"
            "1️⃣ اپلیکیشن <b>v2rayNG</b> یا <b>Hiddify</b> را نصب کنید.\n"
            "2️⃣ از بخش «🔋 سرویس‌ها» لینک اشتراک را کپی کنید.\n"
            "3️⃣ در برنامه روی <code>+</code> بزنید و <b>Import from Clipboard</b> را انتخاب کنید.\n"
            "4️⃣ از منو روی <b>Update Subscription</b> بزنید و متصل شوید."
        ),
        "ios": (
            "🍎 <b>راهنمای اتصال آیفون (iOS)</b>\n\n"
            "1️⃣ اپلیکیشن <b>Streisand</b> یا <b>V2Box</b> را از App Store نصب کنید.\n"
            "2️⃣ لینک اشتراک را از بخش «🔋 سرویس‌ها» کپی کنید.\n"
            "3️⃣ در برنامه روی <code>+</code> بزنید، لینک را وارد و ذخیره کنید و متصل شوید."
        ),
        "windows": (
            "💻 <b>راهنمای اتصال ویندوز (Windows)</b>\n\n"
            "1️⃣ برنامه <b>Hiddify</b> یا <b>v2rayN</b> را دانلود و اجرا کنید.\n"
            "2️⃣ لینک اشتراک خود را کپی کرده و در برنامه اضافه (Paste / New Profile) کنید.\n"
            "3️⃣ سرورها را آپدیت کرده و دکمه Connect را بزنید."
        ),
        "mac": (
            "🖥 <b>راهنمای اتصال مک (macOS)</b>\n\n"
            "1️⃣ برنامه <b>Hiddify</b> یا <b>V2Box / Streisand</b> را نصب کنید.\n"
            "2️⃣ لینک اشتراک را از بخش «🔋 سرویس‌ها» کپی و در برنامه وارد کنید و متصل شوید."
        ),
        "linux": (
            "🐧 <b>راهنمای اتصال لینوکس (Linux)</b>\n\n"
            "1️⃣ برنامه <b>Hiddify</b> یا <b>Nekoray</b> را نصب کنید.\n"
            "2️⃣ لینک اشتراک را به عنوان Subscription جدید وارد کرده و آپدیت کنید."
        ),
    }
    await cb.message.answer(guides.get(os_name, "راهنما موجود نیست."), parse_mode="HTML")
    await cb.answer()


@router.message(Command("backup"))
async def cmd_admin_backup(message: Message) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        return
    ok, msg = await send_backup_to_telegram(message.bot, chat_id=message.chat.id, reason="بکاپ دستی از تلگرام")
    if not ok:
        await message.answer(f"❌ {msg}")


@router.message(Command("stats"))
async def cmd_admin_stats(message: Message) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        return
    factory = get_session_factory()
    async with factory() as session:
        total_customers = (await session.execute(select(func.count(Customer.id)))).scalar_one()
        total_accounts = (await session.execute(select(func.count(VpnAccount.id)))).scalar_one()
        total_orders = (
            await session.execute(
                select(func.count(Order.id)).where(Order.status.in_(["paid", "provisioned"]))
            )
        ).scalar_one()
        total_revenue = (
            await session.execute(
                select(func.coalesce(func.sum(Order.total_tomans), 0)).where(
                    Order.status.in_(["paid", "provisioned"])
                )
            )
        ).scalar_one()
    await message.answer(
        f"📊 <b>آمار سریع Pintra Bot</b>\n"
        f"👥 کل کاربران: <b>{total_customers}</b>\n"
        f"🔋 سرویس‌های متصل: <b>{total_accounts}</b>\n"
        f"🧾 سفارش‌های موفق: <b>{total_orders}</b>\n"
        f"💰 مجموع فروش: <b>{format_tomans(int(total_revenue))}</b>",
        parse_mode="HTML",
    )


async def _preapprove_user_by_tg_id(
    tg_id: int,
    admin_tg_id: int,
    vpn_username: str = "",
) -> str:
    factory = get_session_factory()
    async with factory() as session:
        admin_cust = (
            await session.execute(select(Customer).where(Customer.telegram_id == admin_tg_id))
        ).scalar_one_or_none()
        existing = (
            await session.execute(select(Customer).where(Customer.telegram_id == tg_id))
        ).scalar_one_or_none()

        if existing is None:
            cust = Customer(
                telegram_id=tg_id,
                full_name="",
                mobile=None,
                referred_by_id=admin_cust.id if admin_cust else None,
                is_root=(admin_cust is None),
                is_approved=True,
                referral_code=generate_referral_code(),
            )
            session.add(cust)
            await session.flush()
            status_line = f"✅ کاربر با آیدی عددی <code>{tg_id}</code> پیش‌تایید و ثبت شد."
        else:
            existing.is_approved = True
            existing.is_banned = False
            cust = existing
            status_line = f"✅ کاربر با آیدی عددی <code>{tg_id}</code> از قبل وجود داشت و وضعیتش تایید شد."

        vpn_note = ""
        uname = vpn_username.strip()
        if uname:
            user_data = None
            if get_settings().pasarguard_url.strip():
                try:
                    user_data = await PasarGuardClient().get_user(uname)
                except Exception as exc:
                    vpn_note = f"\n⚠️ خطا در استعلام سرویس <code>{uname}</code> از پاسارگارد: {str(exc)[:80]}"
                    uname = ""
                if uname and not user_data:
                    vpn_note = f"\n❌ سرویس <code>{uname}</code> در پنل پاسارگارد یافت نشد و متصل نشد."
                    uname = ""

        if uname:
            existing_acc = (
                await session.execute(
                    select(VpnAccount).where(VpnAccount.pasarguard_username == uname)
                )
            ).scalar_one_or_none()
            if existing_acc:
                existing_acc.customer_id = cust.id
            else:
                session.add(
                    VpnAccount(
                        customer_id=cust.id,
                        pasarguard_username=uname,
                        last_status=str((user_data or {}).get("status") or ""),
                        last_expire=str((user_data or {}).get("expire") or ""),
                        last_data_limit=(user_data or {}).get("data_limit"),
                        last_used_traffic=(user_data or {}).get("used_traffic"),
                        had_next_plan=isinstance((user_data or {}).get("next_plan"), dict) and bool((user_data or {}).get("next_plan")),
                    )
                )
            vpn_note = f"\n🔗 سرویس <code>{uname}</code> تایید و به این کاربر متصل شد."

        await session.commit()

    return (
        f"{status_line}{vpn_note}\n\n"
        f"📌 از این به بعد وقتی این کاربر ربات را <code>/start</code> بزند، "
        f"<b>شماره معرف از او پرسیده نمی‌شود</b> و فقط نام و نام خانوادگی و شماره موبایل خودش را وارد کرده و وارد ربات می‌شود."
    )


@router.message(Command("admin"))
@router.message(F.text == BTN_ADMIN_MENU)
async def cmd_admin_panel(message: Message) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🏭 ساخت و ارسال بالک (Bulk QR)", callback_data="adm_bulk_start")],
            [InlineKeyboardButton(text="➕ افزودن کاربر با آیدی عددی (بدون نیاز به معرف)", callback_data="adm_add_user")],
            [
                InlineKeyboardButton(text="📊 آمار سریع", callback_data="adm_stats"),
                InlineKeyboardButton(text="💾 بکاپ فوری", callback_data="adm_backup"),
            ],
        ]
    )
    await message.answer(
        "🛠 <b>منوی مدیریت سریع ادمین</b>\n\n"
        "• همچنین می‌توانید مستقیماً دستور زیر را بزنید:\n"
        "<code>/adduser 123456789</code>\n"
        "یا همراه با اتصال سرویس پاسارگارد:\n"
        "<code>/adduser 123456789 username</code>",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(Command("adduser"))
async def cmd_admin_adduser(message: Message) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "📌 فرمت دستور:\n"
            "<code>/adduser آیدی_عددی</code>\n"
            "یا همراه با اتصال سرویس:\n"
            "<code>/adduser آیدی_عددی نام_کاربری_پاسارگارد</code>",
            parse_mode="HTML",
        )
        return
    raw_id = normalize_digits(parts[1].strip())
    if not raw_id.isdigit():
        await message.answer("⚠️ آیدی عددی معتبر نیست (فقط عدد وارد کنید).")
        return
    vpn_uname = parts[2].strip() if len(parts) >= 3 else ""
    reply = await _preapprove_user_by_tg_id(int(raw_id), message.from_user.id, vpn_username=vpn_uname)
    await message.answer(reply, parse_mode="HTML")


@router.callback_query(F.data == "adm_stats")
async def cb_adm_stats(cb: CallbackQuery) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        await cb.answer("دسترسی غیرمجاز", show_alert=True)
        return
    await cmd_admin_stats(cb.message)
    await cb.answer()


@router.callback_query(F.data == "adm_backup")
async def cb_adm_backup(cb: CallbackQuery) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        await cb.answer("دسترسی غیرمجاز", show_alert=True)
        return
    ok, msg = await send_backup_to_telegram(cb.bot, chat_id=cb.message.chat.id, reason="بکاپ دستی از منوی ادمین")
    await cb.answer(msg[:180], show_alert=not ok)


@router.callback_query(F.data == "adm_add_user")
async def cb_adm_add_user(cb: CallbackQuery, state: FSMContext) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        await cb.answer("دسترسی غیرمجاز", show_alert=True)
        return
    await state.set_state(AdminAddUserStates.waiting_tg_id)
    await cb.message.answer(
        "➕ <b>افزودن کاربر فعلی با آیدی عددی تلگرام</b>\n\n"
        "لطفاً <b>آیدی عددی تلگرام</b> کاربر را وارد کنید (مثلاً <code>142619551</code>):",
        parse_mode="HTML",
        reply_markup=cancel_keyboard(),
    )
    await cb.answer()


@router.message(AdminAddUserStates.waiting_tg_id)
async def step_adm_tg_id(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        await state.clear()
        return
    raw_id = normalize_digits((message.text or "").strip())
    if not raw_id.isdigit():
        await message.answer("⚠️ لطفاً فقط آیدی عددی (مثلاً 142619551) وارد کنید:")
        return
    await state.update_data(new_user_tg_id=int(raw_id))
    await state.set_state(AdminAddUserStates.waiting_vpn_username)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⏭ رد شدن (بدون اتصال سرویس)", callback_data="adm_add_user_skip_vpn")]]
    )
    await message.answer(
        f"✅ آیدی عددی: <code>{raw_id}</code>\n\n"
        "اگر می‌خواهید سرویس فعلی او در پاسارگارد هم همین الان متصل شود، <b>نام کاربری (Username) پاسارگارد</b> او را بفرستید؛ در غیر این صورت روی دکمه رد شدن بزنید:",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.callback_query(F.data == "adm_add_user_skip_vpn")
async def cb_adm_skip_vpn(cb: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    tg_id = data.get("new_user_tg_id")
    await state.clear()
    if not tg_id:
        await cb.answer("اطلاعات منقضی شده است.", show_alert=True)
        return
    reply = await _preapprove_user_by_tg_id(int(tg_id), cb.from_user.id, vpn_username="")
    await cb.message.answer(reply, parse_mode="HTML", reply_markup=main_menu_keyboard())
    await cb.answer("ثبت شد ✅")


@router.message(AdminAddUserStates.waiting_vpn_username)
async def step_adm_vpn_username(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        await state.clear()
        return
    data = await state.get_data()
    tg_id = data.get("new_user_tg_id")
    await state.clear()
    if not tg_id:
        await message.answer("⚠️ خطا، لطفاً دوباره تلاش کنید.", reply_markup=main_menu_keyboard())
        return
    reply = await _preapprove_user_by_tg_id(int(tg_id), message.from_user.id, vpn_username=(message.text or "").strip())
    await message.answer(reply, parse_mode="HTML", reply_markup=main_menu_keyboard())


# ==============================================================================
# Admin Telegram Inline Bulk Create & QR Sender Wizard
# ==============================================================================
@router.callback_query(F.data == "adm_bulk_start")
async def cb_adm_bulk_start(cb: CallbackQuery, state: FSMContext) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        await cb.answer("دسترسی غیرمجاز", show_alert=True)
        return
    await state.clear()
    pg = PasarGuardClient()
    tpls = await pg.get_user_templates()
    factory = get_session_factory()
    async with factory() as session:
        last_batches = (
            await session.execute(select(BulkBatch).order_by(desc(BulkBatch.id)).limit(3))
        ).scalars().all()

    hist_lines = []
    for b in last_batches:
        hist_lines.append(f"• <code>{b.prefix}{b.base_username}{b.start_number}..{b.start_number + b.count - 1}</code> ({b.created_count} اکانت)")
    hist_txt = ("\n📜 <b>آخرین دسته‌های ساخته‌شده:</b>\n" + "\n".join(hist_lines) + "\n") if hist_lines else ""

    rows = []
    tpl_cache = {}
    for t in tpls:
        tid = str(t.get("id"))
        gb = int((t.get("data_limit") or 0) // (1024 ** 3))
        days = max(1, int((t.get("expire_duration") or 2592000) // 86400))
        pfx = t.get("username_prefix") or ""
        gids = [int(g) for g in (t.get("group_ids") or []) if str(g).isdigit()]
        tpl_cache[tid] = {
            "name": t.get("name") or f"Template #{tid}",
            "prefix": pfx,
            "gb": gb,
            "days": days,
            "group_ids": gids,
        }
        rows.append([
            InlineKeyboardButton(
                text=f"📦 {tpl_cache[tid]['name']} ({pfx or '—'} | {gb}GB/{days}d)",
                callback_data=f"adm_bulk_tpl:{tid}",
            )
        ])

    if not rows:
        await cb.message.answer("⚠️ تمپلیتی از پاسارگارد دریافت نشد. از پنل وب بخش «🏭 ساخت بالک» استفاده کنید.")
        await cb.answer()
        return

    await state.update_data(tpl_cache=tpl_cache)
    await cb.message.answer(
        f"🏭 <b>ساخت و ارسال بالک کاربران (On Hold)</b>\n{hist_txt}\n1️⃣ تمپلیت مورد نظر را انتخاب کنید:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm_bulk_tpl:"))
async def cb_adm_bulk_tpl(cb: CallbackQuery, state: FSMContext) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        return
    tid = cb.data.split(":", 1)[1]
    data = await state.get_data()
    tpl = (data.get("tpl_cache") or {}).get(tid)
    if not tpl:
        await cb.answer("منقضی شده؛ دوباره /admin بزنید.", show_alert=True)
        return
    await state.update_data(selected_tpl=tpl)
    await state.set_state(AdminBulkStates.waiting_base)
    await cb.message.answer(
        f"✅ تمپلیت: <b>{tpl['name']}</b> | پیشوند: <code>{tpl['prefix']}</code>\n\n"
        f"2️⃣ نام پایه (Base Username) را وارد کنید (مثلاً <code>M-N31-</code>):",
        parse_mode="HTML",
        reply_markup=cancel_keyboard(),
    )
    await cb.answer()


@router.message(AdminBulkStates.waiting_base)
async def step_adm_bulk_base(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        await state.clear()
        return
    base = (message.text or "").strip()
    if not base:
        await message.answer("⚠️ نام پایه معتبر وارد کنید:")
        return
    await state.update_data(base_username=base)
    await state.set_state(AdminBulkStates.waiting_count_start)
    await message.answer(
        f"✅ نام پایه: <code>{base}</code>\n\n"
        f"3️⃣ تعداد و شماره شروع را بفرستید:\n"
        f"• فقط تعداد (شروع از 1): مثلاً <code>10</code>\n"
        f"• یا تعداد و شماره شروع: مثلاً <code>10 5</code>",
        parse_mode="HTML",
    )


@router.message(AdminBulkStates.waiting_count_start)
async def step_adm_bulk_count(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        await state.clear()
        return
    parts = normalize_digits((message.text or "").strip()).split()
    if not parts or not parts[0].isdigit():
        await message.answer("⚠️ لطفاً عدد معتبر وارد کنید (مثلاً 10 یا 10 1):")
        return
    count = max(1, min(int(parts[0]), 200))
    start_num = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 1

    data = await state.get_data()
    tpl = data["selected_tpl"]
    base = data["base_username"]
    preview = generate_bulk_usernames(tpl["prefix"], base, start_num, min(count, 3))
    preview_str = " , ".join(f"<code>{u}</code>" for u in preview)
    if count > 3:
        preview_str += f" ... (+{count - 3})"

    await state.update_data(count=count, start_number=start_num)
    await state.set_state(AdminBulkStates.waiting_recipient)

    factory = get_session_factory()
    async with factory() as session:
        recs = (await session.execute(select(BulkRecipient).order_by(desc(BulkRecipient.id)).limit(10))).scalars().all()

    rows = [
        [InlineKeyboardButton(text=f"👤 {r.name} ({r.telegram_id})", callback_data=f"adm_bulk_rec:{r.telegram_id}:{r.name[:24]}")]
        for r in recs
    ]
    rows.append([InlineKeyboardButton(text="👤 ارسال به خودم", callback_data=f"adm_bulk_rec:{message.from_user.id}:خودم")])
    rows.append([InlineKeyboardButton(text="⏭ فقط ساخت (بدون ارسال QR)", callback_data="adm_bulk_rec:0:none")])

    await message.answer(
        f"✨ <b>پیش‌نمایش ({count} کاربر):</b>\n{preview_str}\n\n"
        f"4️⃣ گیرنده QRها را از دکمه‌ها انتخاب کنید یا <b>آیدی عددی تلگرام</b> گیرنده را تایپ کنید:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def _ask_sender_bot_or_run(target_msg: Message, state: FSMContext, chat_id: int, rec_name: str, main_bot) -> None:
    await state.update_data(recipient_chat_id=chat_id if chat_id != 0 else None, recipient_name=rec_name)
    factory = get_session_factory()
    async with factory() as session:
        sbs = (await session.execute(select(SenderBot).order_by(desc(SenderBot.id)))).scalars().all()

    if not chat_id or not sbs:
        await _run_telegram_bulk_now(target_msg, state, sender_bot_id=None, main_bot=main_bot)
        return

    rows = [[InlineKeyboardButton(text=f"🤖 {sb.name}", callback_data=f"adm_bulk_go:{sb.id}")] for sb in sbs]
    rows.append([InlineKeyboardButton(text="🤖 ربات اصلی (Pintra)", callback_data="adm_bulk_go:0")])
    await target_msg.answer(
        "5️⃣ با کدام ربات فرستنده ارسال شود؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def _run_telegram_bulk_now(target_msg: Message, state: FSMContext, sender_bot_id: Optional[int], main_bot) -> None:
    data = await state.get_data()
    await state.clear()
    tpl = data.get("selected_tpl")
    if not tpl:
        await target_msg.answer("⚠️ اطلاعات منقضی شده است.", reply_markup=main_menu_keyboard())
        return

    await target_msg.answer("⏳ در حال ساخت کاربران در پاسارگارد و ارسال QRها...", reply_markup=main_menu_keyboard())
    pg = PasarGuardClient()
    factory = get_session_factory()
    async with factory() as session:
        res = await execute_bulk_create_and_send(
            session,
            pg,
            template_name=tpl["name"],
            prefix=tpl["prefix"],
            base_username=data["base_username"],
            start_number=int(data["start_number"]),
            count=int(data["count"]),
            data_limit_gb=int(tpl["gb"]),
            duration_days=int(tpl["days"]),
            group_ids=tpl.get("group_ids") or [],
            status_mode="on_hold",
            recipient_chat_id=data.get("recipient_chat_id"),
            recipient_name=data.get("recipient_name") or "",
            sender_bot_id=sender_bot_id,
            main_bot=main_bot,
        )
    await target_msg.answer(
        f"✅ <b>عملیات بالک انجام شد (#{res.batch_id})</b>\n"
        f"🆕 ساخته‌شده: <b>{len(res.created_items)}</b>\n"
        f"✈️ ارسال‌شده: <b>{res.sent_count}</b>\n"
        f"⚠️ خطاها: <b>{len(res.errors) + len(res.send_errors)}</b>",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm_bulk_rec:"))
async def cb_adm_bulk_rec(cb: CallbackQuery, state: FSMContext) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        return
    parts = cb.data.split(":", 2)
    chat_id = int(parts[1])
    rec_name = parts[2] if len(parts) > 2 else ""
    await _ask_sender_bot_or_run(cb.message, state, chat_id, rec_name, cb.bot)
    await cb.answer()


@router.message(AdminBulkStates.waiting_recipient)
async def step_adm_bulk_rec_text(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in get_settings().admin_ids:
        await state.clear()
        return
    raw = normalize_digits((message.text or "").strip())
    if not raw.lstrip("-").isdigit():
        await message.answer("⚠️ لطفاً آیدی عددی معتبر وارد کنید یا از دکمه‌ها انتخاب کنید:")
        return
    await _ask_sender_bot_or_run(message, state, int(raw), raw, message.bot)


@router.callback_query(F.data.startswith("adm_bulk_go:"))
async def cb_adm_bulk_go(cb: CallbackQuery, state: FSMContext) -> None:
    if cb.from_user.id not in get_settings().admin_ids:
        return
    sb_raw = int(cb.data.split(":", 1)[1])
    await cb.answer("شروع شد ⏳")
    await _run_telegram_bulk_now(cb.message, state, sender_bot_id=(sb_raw or None), main_bot=cb.bot)
