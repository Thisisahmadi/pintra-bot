from __future__ import annotations

import logging
from typing import Optional

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, ReplyKeyboardRemove
from sqlalchemy import select

from app.bot.keyboards import contact_request_keyboard, main_menu_keyboard
from app.bot.states import OnboardingStates
from app.config import get_settings
from app.db.database import get_session_factory, get_setting
from app.db.models import Customer
from app.services.referral import find_referrer_by_mobile
from app.utils import generate_referral_code, normalize_mobile

logger = logging.getLogger(__name__)
router = Router(name="onboarding")


async def get_customer_by_tg(tg_id: int) -> Optional[Customer]:
    factory = get_session_factory()
    async with factory() as session:
        return (
            await session.execute(select(Customer).where(Customer.telegram_id == tg_id))
        ).scalar_one_or_none()


async def ensure_approved_or_start_onboarding(message: Message, state: FSMContext) -> Optional[Customer]:
    """
    Returns approved Customer, or initiates invite-only onboarding and returns None.
    """
    if not message.from_user:
        return None
    tg_id = message.from_user.id
    customer = await get_customer_by_tg(tg_id)
    if customer and customer.is_banned:
        await message.answer("⛔ حساب کاربری شما مسدود شده است. لطفاً با پشتیبانی تماس بگیرید.")
        return None
    if customer and customer.is_approved and customer.mobile:
        return customer

    # Start onboarding
    await state.clear()
    await state.set_state(OnboardingStates.waiting_full_name)
    await message.answer(
        "👋 سلام! به ربات <b>پینترا نت (Pintra)</b> خوش آمدید.\n\n"
        "♾️ <b>تمامی سرویس‌های ما بدون محدودیت کاربر و دستگاه هستند.</b>\n"
        "🔐 این سرویس به صورت <b>دعوت‌نامه‌ای (Invite-Only)</b> فعالیت می‌کند.\n"
        "برای فعال‌سازی حساب کاربری، لطفاً ابتدا <b>نام و نام خانوادگی</b> خود را وارد کنید:",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    return None


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    customer = await ensure_approved_or_start_onboarding(message, state)
    if customer is None:
        return

    factory = get_session_factory()
    async with factory() as session:
        welcome = await get_setting(session, "welcome_text")
    is_admin = bool(message.from_user and message.from_user.id in get_settings().admin_ids)
    await message.answer(welcome, parse_mode="HTML", reply_markup=main_menu_keyboard(is_admin=is_admin))


@router.message(OnboardingStates.waiting_full_name)
async def step_full_name(message: Message, state: FSMContext) -> None:
    full_name = (message.text or "").strip()
    if len(full_name) < 3 or len(full_name) > 100:
        await message.answer("⚠️ لطفاً نام و نام خانوادگی معتبر (حداقل ۳ حرف) وارد کنید:")
        return

    await state.update_data(full_name=full_name)
    await state.set_state(OnboardingStates.waiting_mobile)
    await message.answer(
        f"✅ متشکرم <b>{full_name}</b>.\n\n"
        "📱 حالا لطفاً <b>شماره موبایل</b> خود را با دکمه زیر ارسال کنید (یا به صورت <code>09123456789</code> تایپ کنید):",
        parse_mode="HTML",
        reply_markup=contact_request_keyboard(),
    )


@router.message(OnboardingStates.waiting_mobile)
async def step_mobile(message: Message, state: FSMContext) -> None:
    raw_phone = ""
    if message.contact and message.contact.phone_number:
        raw_phone = message.contact.phone_number
    elif message.text:
        raw_phone = message.text.strip()

    mobile = normalize_mobile(raw_phone)
    if not mobile:
        await message.answer(
            "⚠️ شماره موبایل معتبر نیست. لطفاً روی دکمه <b>«📱 ارسال شماره موبایل من»</b> بزنید "
            "یا شماره را به فرمت <code>09123456789</code> وارد کنید:",
            parse_mode="HTML",
            reply_markup=contact_request_keyboard(),
        )
        return

    assert message.from_user is not None
    tg_id = message.from_user.id
    tg_username = message.from_user.username
    data = await state.get_data()
    full_name = data.get("full_name", message.from_user.full_name or "")
    settings = get_settings()

    factory = get_session_factory()
    async with factory() as session:
        # Check if mobile is already bound to ANOTHER telegram_id
        existing_by_mobile = (
            await session.execute(select(Customer).where(Customer.mobile == mobile))
        ).scalar_one_or_none()

        if existing_by_mobile is not None:
            if existing_by_mobile.telegram_id and existing_by_mobile.telegram_id != tg_id:
                await message.answer(
                    "⚠️ این شماره موبایل قبلاً به یک اکانت تلگرام دیگر متصل شده است. لطفاً با پشتیبانی تماس بگیرید."
                )
                return

            # Pre-seeded / Root customer claiming their account!
            existing_by_mobile.telegram_id = tg_id
            existing_by_mobile.telegram_username = tg_username
            if full_name:
                existing_by_mobile.full_name = full_name
            if existing_by_mobile.is_approved or existing_by_mobile.is_root or tg_id in settings.admin_ids:
                existing_by_mobile.is_approved = True
                if tg_id in settings.admin_ids:
                    existing_by_mobile.is_root = True
                await session.commit()
                await state.clear()
                welcome = await get_setting(session, "welcome_text")
                await message.answer(
                    f"🎉 خوش آمدید <b>{existing_by_mobile.full_name}</b>! حساب شما تایید و فعال شد.\n\n{welcome}",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(is_admin=(tg_id in settings.admin_ids)),
                )
                return

        invite_only = (await get_setting(session, "invite_only_enabled", "true")).lower() == "true"
        is_admin = tg_id in settings.admin_ids
        existing_by_tg = (
            await session.execute(select(Customer).where(Customer.telegram_id == tg_id))
        ).scalar_one_or_none()
        is_preapproved_by_tg = bool(
            existing_by_tg and (existing_by_tg.is_approved or existing_by_tg.is_root)
        )

        # Admins, pre-approved users (added by numeric telegram_id), or non-invite-only mode skip referrer
        if is_admin or is_preapproved_by_tg or not invite_only:
            cust = existing_by_tg
            if cust is None:
                cust = Customer(
                    telegram_id=tg_id,
                    telegram_username=tg_username,
                    full_name=full_name,
                    mobile=mobile,
                    is_root=is_admin,
                    is_approved=True,
                    referral_code=generate_referral_code(),
                )
                session.add(cust)
            else:
                cust.full_name = full_name
                cust.mobile = mobile
                cust.telegram_username = tg_username
                cust.is_approved = True
                if is_admin:
                    cust.is_root = True
            await session.commit()
            await state.clear()
            welcome = await get_setting(session, "welcome_text")
            await message.answer(
                f"✅ ثبت‌نام شما با موفقیت انجام شد!\n\n{welcome}",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(is_admin=is_admin),
            )
            return

    # Otherwise, invite-only is active -> ask for referrer's mobile
    await state.update_data(mobile=mobile)
    await state.set_state(OnboardingStates.waiting_referrer_mobile)
    await message.answer(
        "🤝 <b>تایید معرف (Invite-Only)</b>\n\n"
        "لطفاً <b>شماره موبایل معرف</b> خود (شخصی که شما را به پینترا معرفی کرده) را وارد کنید:\n"
        "مثال: <code>09123456789</code>",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(OnboardingStates.waiting_referrer_mobile)
async def step_referrer_mobile(message: Message, state: FSMContext) -> None:
    ref_mobile = normalize_mobile(message.text or "")
    if not ref_mobile:
        await message.answer(
            "⚠️ فرمت شماره موبایل معرف صحیح نیست. لطفاً به صورت ۱۱ رقمی (مثلاً <code>09123456789</code>) وارد کنید:",
            parse_mode="HTML",
        )
        return

    data = await state.get_data()
    my_mobile = data.get("mobile", "")
    full_name = data.get("full_name", "")

    if ref_mobile == my_mobile:
        await message.answer("⚠️ نمی‌توانید شماره خودتان را به عنوان معرف وارد کنید! لطفاً شماره معرف خود را بنویسید:")
        return

    assert message.from_user is not None
    tg_id = message.from_user.id
    tg_username = message.from_user.username

    factory = get_session_factory()
    async with factory() as session:
        referrer = await find_referrer_by_mobile(session, ref_mobile)
        if referrer is None:
            await message.answer(
                "❌ این شماره موبایل به عنوان معرف مجاز در سیستم ثبت نشده است.\n"
                "لطفاً شماره موبایل صحیح معرف خود را وارد کنید:"
            )
            return

        cust = (
            await session.execute(select(Customer).where(Customer.telegram_id == tg_id))
        ).scalar_one_or_none()
        if cust is None:
            cust = Customer(
                telegram_id=tg_id,
                telegram_username=tg_username,
                full_name=full_name,
                mobile=my_mobile,
                referred_by_id=referrer.id,
                is_approved=True,
                referral_code=generate_referral_code(),
            )
            session.add(cust)
        else:
            cust.full_name = full_name
            cust.mobile = my_mobile
            cust.referred_by_id = referrer.id
            cust.is_approved = True

        await session.commit()
        welcome = await get_setting(session, "welcome_text")

    await state.clear()
    await message.answer(
        f"🎉 <b>عضویت شما با موفقیت تایید شد!</b>\n"
        f"👤 نام: {full_name}\n"
        f"📱 موبایل: <code>{my_mobile}</code>\n"
        f"🤝 معرف: {referrer.full_name} (<code>{referrer.mobile}</code>)\n\n"
        f"{welcome}",
        parse_mode="HTML",
        reply_markup=main_menu_keyboard(),
    )

    # Notify admins about new invite-only registration
    for admin_id in get_settings().admin_ids:
        try:
            await message.bot.send_message(
                admin_id,
                f"🆕 <b>عضو جدید ثبت‌نام کرد</b>\n"
                f"👤 {full_name} | <code>{my_mobile}</code>\n"
                f"🤝 معرف: {referrer.full_name} (<code>{referrer.mobile}</code>)",
                parse_mode="HTML",
            )
        except Exception:
            pass
