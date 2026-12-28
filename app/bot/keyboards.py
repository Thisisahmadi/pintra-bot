from __future__ import annotations

from typing import List, Optional

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.db.models import Plan
from app.utils import format_plan_label_fa, format_tomans

# Main ReplyKeyboard labels (clean pro layout)
BTN_BUY = "🛒 خرید سرویس"
BTN_RENEW = "⚡ تمدید سرویس"
BTN_SERVICES = "🔋 سرویس‌ها"
BTN_PLANS = "📣 تعرفه‌ها"
BTN_HISTORY = "🧾 تاریخچه و فاکتور"
BTN_ACCOUNT = "👤 حساب کاربری"
BTN_WALLET = "💰 کیف پول"
BTN_FREE_CREDIT = "🔥 زیرمجموعه‌گیری"
BTN_WEB_PANEL = "🌐 پنل وب"
BTN_GUIDE = "🔗 راهنمای اتصال"
BTN_FREE_TEST = "⌛ تست رایگان"
BTN_SUPPORT = "💬 پشتیبانی"
BTN_CANCEL = "❌ انصراف"


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_RENEW), KeyboardButton(text=BTN_BUY)],
            [
                KeyboardButton(text=BTN_HISTORY),
                KeyboardButton(text=BTN_PLANS),
                KeyboardButton(text=BTN_SERVICES),
            ],
            [
                KeyboardButton(text=BTN_FREE_CREDIT),
                KeyboardButton(text=BTN_WALLET),
                KeyboardButton(text=BTN_ACCOUNT),
            ],
            [
                KeyboardButton(text=BTN_FREE_TEST),
                KeyboardButton(text=BTN_GUIDE),
                KeyboardButton(text=BTN_WEB_PANEL),
            ],
            [KeyboardButton(text=BTN_SUPPORT)],
        ],
        resize_keyboard=True,
        input_field_placeholder="از منوی زیر انتخاب کنید...",
    )


def guide_platforms_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📱 Android", callback_data="guide_os:android"),
                InlineKeyboardButton(text="💻 Windows", callback_data="guide_os:windows"),
            ],
            [
                InlineKeyboardButton(text="🍎 iOS", callback_data="guide_os:ios"),
                InlineKeyboardButton(text="🖥 Mac", callback_data="guide_os:mac"),
            ],
            [InlineKeyboardButton(text="🐧 Linux", callback_data="guide_os:linux")],
        ]
    )


def contact_request_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 ارسال شماره موبایل من", request_contact=True)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
    )


def wallet_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ شارژ ۱۰۰٬۰۰۰ تومان", callback_data="wallet_topup:100000"),
                InlineKeyboardButton(text="➕ شارژ ۲۰۰٬۰۰۰ تومان", callback_data="wallet_topup:200000"),
            ],
            [
                InlineKeyboardButton(text="➕ شارژ ۵۰۰٬۰۰۰ تومان", callback_data="wallet_topup:500000"),
                InlineKeyboardButton(text="✏️ مبلغ دلخواه", callback_data="wallet_topup:custom"),
            ],
        ]
    )


def account_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧾 تاریخچه سفارش‌ها و فاکتورها", callback_data="history:0")],
            [InlineKeyboardButton(text="🔗 اتصال سرویس فعلی (پاسارگارد)", callback_data="link_account")],
            [InlineKeyboardButton(text="🌐 رمز و لینک پنل وب مشتری", callback_data="portal_pass")],
        ]
    )


def plans_inline_keyboard(
    plans: List[Plan],
    custom_enabled: bool,
    mode: str = "new",
    target_username: str = "",
) -> InlineKeyboardMarkup:
    """
    mode: 'new' | 'renew_now' | 'next_plan'
    """
    rows: List[List[InlineKeyboardButton]] = []
    for p in plans:
        label = format_plan_label_fa(p.data_limit_gb, p.duration_days)
        text = f"📦 {label} | {format_tomans(p.price_tomans)}"
        cb = f"buy_plan:{mode}:{p.id}:{target_username}"
        rows.append([InlineKeyboardButton(text=text, callback_data=cb)])

    if custom_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎛 ساخت پلن دلخواه (گیگی / روزی)",
                    callback_data=f"custom_plan:{mode}:{target_username}",
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_actions_keyboard(username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔗 لینک و QR", callback_data=f"svc_qr:{username}"),
                InlineKeyboardButton(text="🔄 بروزرسانی وضعیت", callback_data=f"svc_refresh:{username}"),
            ],
            [
                InlineKeyboardButton(text="♻️ تمدید سرویس", callback_data=f"svc_renew:{username}"),
            ],
        ]
    )


def payment_link_keyboard(payment_url: str, invoice_code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 ورود به درگاه پرداخت آنلاین", url=payment_url)],
            [InlineKeyboardButton(text="🧾 مشاهده وضعیت فاکتور", callback_data=f"inv_view:{invoice_code}")],
        ]
    )
