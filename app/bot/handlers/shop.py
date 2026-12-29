from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.bot.handlers.onboarding import ensure_approved_or_start_onboarding, get_customer_by_tg
from app.bot.keyboards import (
    BTN_BUY,
    BTN_PLANS,
    BTN_RENEW,
    cancel_keyboard,
    main_menu_keyboard,
    payment_link_keyboard,
    plans_inline_keyboard,
)
from app.bot.states import CustomPlanStates
from app.db.database import get_session_factory
from app.db.models import CustomPlanConfig, Customer, Plan, VpnAccount
from app.services.orders import create_order_and_payment, fulfill_paid_order, order_type_label
from app.services.pricing import CustomPlanValidationError, calculate_custom_plan_price
from app.utils import format_plan_label_fa, format_tomans, normalize_digits

logger = logging.getLogger(__name__)
router = Router(name="shop")


async def _send_plans_menu(target_msg: Message, mode: str = "new", target_username: str = "") -> None:
    factory = get_session_factory()
    async with factory() as session:
        plans = (
            await session.execute(
                select(Plan)
                .where(Plan.is_active.is_(True))
                .order_by(Plan.sort_order.asc(), Plan.id.asc())
            )
        ).scalars().all()
        custom_cfg = await session.get(CustomPlanConfig, 1)
        custom_enabled = bool(custom_cfg and custom_cfg.enabled)

    if not plans and not custom_enabled:
        await target_msg.answer("📣 در حال حاضر هیچ پلن فعالی تعریف نشده است. لطفاً با پشتیبانی تماس بگیرید.")
        return

    header = f"📣 <b>{order_type_label(mode)}</b>\n"
    if target_username:
        header += f"👤 سرویس: <code>{target_username}</code>\n"
    header += (
        "✨ <b>تمامی سرویس‌ها بدون محدودیت تعداد کاربر و دستگاه هستند.</b>\n\n"
        "یکی از پلن‌های زیر را انتخاب کنید یا پلن دلخواه خود را بسازید:"
    )
    await target_msg.answer(
        header,
        parse_mode="HTML",
        reply_markup=plans_inline_keyboard(plans, custom_enabled, mode=mode, target_username=target_username),
    )


@router.message(F.text == BTN_BUY)
async def show_buy_new(message: Message, state: FSMContext) -> None:
    customer = await ensure_approved_or_start_onboarding(message, state)
    if not customer:
        return
    await _send_plans_menu(message, mode="new", target_username="")


@router.message(F.text == BTN_PLANS)
async def show_plans(message: Message, state: FSMContext) -> None:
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
    if accounts:
        rows = [
            [
                InlineKeyboardButton(
                    text=f"♻️ تمدید سرویس فعلی ({acc.pasarguard_username})",
                    callback_data=f"svc_renew:{acc.pasarguard_username}",
                )
            ]
            for acc in accounts
        ]
        rows.append([InlineKeyboardButton(text="➕ خرید سرویس جدید", callback_data="shop_new_service")])
        await message.answer(
            "📣 <b>انتخاب نوع سفارش</b>\n\n"
            "شما در حال حاضر سرویس فعال دارید. می‌خواهید سرویس فعلی خود را تمدید کنید یا سرویس جدیدی بخرید؟",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return
    await _send_plans_menu(message, mode="new", target_username="")


@router.callback_query(F.data == "shop_new_service")
async def cb_shop_new_service(cb: CallbackQuery) -> None:
    await _send_plans_menu(cb.message, mode="new", target_username="")
    await cb.answer()


@router.message(F.text == BTN_RENEW)
async def show_renew_picker(message: Message, state: FSMContext) -> None:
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
            "⚡ هنوز سرویسی برای تمدید به حساب شما متصل نیست.\n"
            "برای خرید سرویس جدید روی <b>«🛒 خرید سرویس»</b> بزنید یا برای اتصال سرویس قدیمی با <b>💬 پشتیبانی</b> تماس بگیرید.",
            parse_mode="HTML",
        )
        return

    if len(accounts) == 1:
        await _send_plans_menu(message, mode="renew_now", target_username=accounts[0].pasarguard_username)
        return

    rows = [
        [
            InlineKeyboardButton(
                text=f"♻️ تمدید سرویس {acc.pasarguard_username}",
                callback_data=f"svc_renew:{acc.pasarguard_username}",
            )
        ]
        for acc in accounts
    ]
    await message.answer(
        "⚡ <b>تمدید سرویس</b>\n\nسرویس مورد نظر برای تمدید را انتخاب کنید:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("svc_renew:"))
async def cb_service_renew(cb: CallbackQuery) -> None:
    username = cb.data.split(":", 1)[1]
    await _send_plans_menu(cb.message, mode="renew_now", target_username=username)
    await cb.answer()


@router.callback_query(F.data.startswith("buy_plan:"))
async def cb_buy_fixed_plan(cb: CallbackQuery) -> None:
    parts = cb.data.split(":", 3)
    mode = parts[1]
    plan_id = int(parts[2])
    target_username = parts[3] if len(parts) > 3 else ""

    if mode == "renew_now" and not target_username:
        await cb.answer("سرویس هدف برای تمدید مشخص نشده است. لطفاً از منوی تمدید اقدام کنید.", show_alert=True)
        return

    customer = await get_customer_by_tg(cb.from_user.id)
    if not customer or not customer.is_approved:
        await cb.answer("لطفاً ابتدا ثبت‌نام کنید (/start).", show_alert=True)
        return

    factory = get_session_factory()
    async with factory() as session:
        plan = await session.get(Plan, plan_id)
        cust = await session.get(Customer, customer.id)
        if not plan or not plan.is_active or not cust:
            await cb.answer("این پلن در دسترس نیست.", show_alert=True)
            return

        order, invoice, req_res = await create_order_and_payment(
            session=session,
            customer=cust,
            order_type=mode,
            plan_title=plan.title,
            data_limit_gb=plan.data_limit_gb,
            duration_days=plan.duration_days,
            total_tomans=plan.price_tomans,
            plan_id=plan.id,
            is_custom_plan=False,
            target_username=target_username or None,
        )

        if order.payable_tomans == 0:
            ok, msg = await fulfill_paid_order(session, order, invoice, bot=cb.bot)
            if not ok:
                await cb.message.answer(f"⚠️ {msg}")
            await cb.answer("با اعتبار کیف پول پرداخت و فعال شد ✅")
            return

    if not req_res or not req_res.success:
        err = req_res.message if req_res else "خطا در اتصال به درگاه پرداخت"
        await cb.message.answer(f"❌ <b>خطا در ایجاد لینک پرداخت:</b>\n{err}", parse_mode="HTML")
        await cb.answer()
        return

    plan_label = format_plan_label_fa(plan.data_limit_gb, plan.duration_days)
    text = (
        f"🧾 <b>پیش‌فاکتور صادر شد</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🔢 شماره فاکتور: <code>{invoice.invoice_code}</code>\n"
        f"📦 {order_type_label(mode)} — <b>{plan_label}</b>\n"
        f"♾️ تعداد کاربر مجاز: <b>بدون محدودیت کاربر</b>\n"
        f"💰 مبلغ کل: {format_tomans(order.total_tomans)}\n"
    )
    if order.wallet_used_tomans > 0:
        text += f"🎁 کسر از اعتبار کیف پول: {format_tomans(order.wallet_used_tomans)}\n"
    text += (
        f"💳 مبلغ قابل پرداخت: <b>{format_tomans(order.payable_tomans)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ <b>توجه مهم:</b> لطفاً پیش از ورود به درگاه پرداخت، <b>فیلترشکن (VPN) خود را خاموش کنید</b>.\n"
        f"پس از پرداخت موفق، سرویس بلافاصله فعال و فاکتور نهایی برایتان ارسال می‌شود."
    )
    await cb.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=payment_link_keyboard(req_res.payment_url, invoice.invoice_code),
    )
    await cb.answer()


# ==============================================================================
# Custom Plan Builder (گیگی + روزی)
# ==============================================================================
@router.callback_query(F.data.startswith("custom_plan:"))
async def cb_start_custom_plan(cb: CallbackQuery, state: FSMContext) -> None:
    parts = cb.data.split(":", 2)
    mode = parts[1]
    target_username = parts[2] if len(parts) > 2 else ""

    factory = get_session_factory()
    async with factory() as session:
        cfg = await session.get(CustomPlanConfig, 1)

    if not cfg or not cfg.enabled:
        await cb.answer("ساخت پلن دلخواه در حال حاضر غیرفعال است.", show_alert=True)
        return

    await state.clear()
    await state.update_data(mode=mode, target_username=target_username)
    await state.set_state(CustomPlanStates.waiting_gb)
    await cb.message.answer(
        f"🎛 <b>ساخت پلن دلخواه ({order_type_label(mode)})</b>\n\n"
        f"💰 تعرفه هر گیگابایت: <b>{format_tomans(cfg.price_per_gb)}</b>\n"
        f"💰 تعرفه هر روز: <b>{format_tomans(cfg.price_per_day)}</b>\n\n"
        f"1️⃣ لطفاً <b>حجم مورد نیاز به گیگابایت</b> را وارد کنید (بین {cfg.min_gb} تا {cfg.max_gb}):",
        parse_mode="HTML",
        reply_markup=cancel_keyboard(),
    )
    await cb.answer()


@router.message(CustomPlanStates.waiting_gb)
async def step_custom_gb(message: Message, state: FSMContext) -> None:
    raw = normalize_digits((message.text or "").strip())
    if not raw.isdigit():
        await message.answer("⚠️ لطفاً فقط عدد صحیح وارد کنید (مثلاً 50):")
        return
    gb = int(raw)

    factory = get_session_factory()
    async with factory() as session:
        cfg = await session.get(CustomPlanConfig, 1)
    assert cfg is not None

    if gb < cfg.min_gb or gb > cfg.max_gb:
        await message.answer(f"⚠️ حجم باید بین {cfg.min_gb} تا {cfg.max_gb} گیگابایت باشد. دوباره وارد کنید:")
        return

    await state.update_data(custom_gb=gb)
    await state.set_state(CustomPlanStates.waiting_days)
    await message.answer(
        f"✅ حجم انتخابی: <b>{gb} گیگابایت</b>\n\n"
        f"2️⃣ حالا <b>مدت زمان به روز</b> را وارد کنید (بین {cfg.min_days} تا {cfg.max_days} روز):",
        parse_mode="HTML",
    )


@router.message(CustomPlanStates.waiting_days)
async def step_custom_days(message: Message, state: FSMContext) -> None:
    raw = normalize_digits((message.text or "").strip())
    if not raw.isdigit():
        await message.answer("⚠️ لطفاً فقط عدد صحیح وارد کنید (مثلاً 30):")
        return
    days = int(raw)

    data = await state.get_data()
    gb = int(data["custom_gb"])
    mode = data.get("mode", "new")
    target_username = data.get("target_username", "")

    factory = get_session_factory()
    async with factory() as session:
        cfg = await session.get(CustomPlanConfig, 1)
    assert cfg is not None

    try:
        bd = calculate_custom_plan_price(cfg, gb, days)
    except CustomPlanValidationError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    await state.update_data(custom_days=days, total_tomans=bd.total_tomans)
    await state.set_state(CustomPlanStates.confirm)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 تایید و دریافت لینک پرداخت", callback_data="confirm_custom_pay")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="cancel_custom_pay")],
        ]
    )
    summary = (
        f"🎛 <b>پیش‌نمایش پلن دلخواه شما</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 نوع: {order_type_label(mode)}\n"
    )
    if target_username:
        summary += f"👤 سرویس: <code>{target_username}</code>\n"
    summary += (
        f"📊 پلن انتخابی: <b>{format_plan_label_fa(bd.gb, bd.days)}</b>\n"
        f"♾️ تعداد کاربر مجاز: <b>بدون محدودیت کاربر</b>\n"
        f"• هزینه حجم ({bd.gb} گیگ): {format_tomans(bd.gb_cost)}\n"
        f"• هزینه زمان ({bd.days} روز): {format_tomans(bd.days_cost)}\n"
    )
    if bd.base_price > 0:
        summary += f"🔧 هزینه پایه: {format_tomans(bd.base_price)}\n"
    summary += (
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 جمع کل: <b>{format_tomans(bd.total_tomans)}</b>"
    )
    await message.answer(summary, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "cancel_custom_pay")
async def cb_cancel_custom(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.message.answer("❌ ساخت پلن دلخواه لغو شد.", reply_markup=main_menu_keyboard())
    await cb.answer()


@router.callback_query(F.data == "confirm_custom_pay")
async def cb_confirm_custom(cb: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data or "custom_gb" not in data or "custom_days" not in data:
        await cb.answer("اطلاعات پلن منقضی شده است، لطفاً دوباره اقدام کنید.", show_alert=True)
        return

    gb = int(data["custom_gb"])
    days = int(data["custom_days"])
    mode = data.get("mode", "new")
    target_username = data.get("target_username", "")
    await state.clear()

    if mode == "renew_now" and not target_username:
        await cb.answer("سرویس هدف برای تمدید مشخص نشده است. لطفاً از منوی تمدید اقدام کنید.", show_alert=True)
        return

    customer = await get_customer_by_tg(cb.from_user.id)
    if not customer or not customer.is_approved:
        await cb.answer("لطفاً ابتدا /start را بزنید.", show_alert=True)
        return

    factory = get_session_factory()
    async with factory() as session:
        cfg = await session.get(CustomPlanConfig, 1)
        cust = await session.get(Customer, customer.id)
        assert cfg is not None and cust is not None
        try:
            bd = calculate_custom_plan_price(cfg, gb, days)
        except CustomPlanValidationError as exc:
            await cb.message.answer(f"⚠️ {exc}", reply_markup=main_menu_keyboard())
            await cb.answer()
            return

        order, invoice, req_res = await create_order_and_payment(
            session=session,
            customer=cust,
            order_type=mode,
            plan_title=format_plan_label_fa(gb, days),
            data_limit_gb=gb,
            duration_days=days,
            total_tomans=bd.total_tomans,
            is_custom_plan=True,
            target_username=target_username or None,
        )

        if order.payable_tomans == 0:
            ok, msg = await fulfill_paid_order(session, order, invoice, bot=cb.bot)
            if not ok:
                await cb.message.answer(f"⚠️ {msg}", reply_markup=main_menu_keyboard())
            else:
                await cb.message.answer("✅ با اعتبار کیف پول پرداخت و فعال شد!", reply_markup=main_menu_keyboard())
            await cb.answer()
            return

    if not req_res or not req_res.success:
        err = req_res.message if req_res else "خطا در اتصال به درگاه پرداخت"
        await cb.message.answer(
            f"❌ <b>خطا در ایجاد لینک پرداخت:</b>\n{err}",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        await cb.answer()
        return

    await cb.message.answer(
        f"🧾 <b>پیش‌فاکتور پلن دلخواه ({invoice.invoice_code})</b>\n"
        f"💳 مبلغ قابل پرداخت: <b>{format_tomans(order.payable_tomans)}</b>\n\n"
        f"⚠️ <b>توجه مهم:</b> لطفاً پیش از ورود به درگاه پرداخت، <b>فیلترشکن (VPN) خود را خاموش کنید</b>.\n\n"
        f"برای پرداخت آنلاین روی دکمه زیر بزنید:",
        parse_mode="HTML",
        reply_markup=payment_link_keyboard(req_res.payment_url, invoice.invoice_code),
    )
    await cb.message.answer("بازگشت به منوی اصلی:", reply_markup=main_menu_keyboard())
    await cb.answer()
