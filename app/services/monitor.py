from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_setting
from app.db.models import Customer, NotificationLog, VpnAccount
from app.services.pasarguard import PasarGuardClient
from app.utils import format_bytes_gb, ts_to_jalali_str

logger = logging.getLogger(__name__)


def _has_next_plan(user_data: Dict[str, Any]) -> bool:
    np = user_data.get("next_plan")
    return isinstance(np, dict) and bool(np)


def _parse_int_thresholds(raw: str) -> List[int]:
    vals: List[int] = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            vals.append(int(part))
    # Sort ascending so we can pick the tightest crossed threshold
    return sorted(set(vals))


def _format_mb_label(mb: int) -> str:
    if mb >= 1024 and mb % 1024 == 0:
        return f"{mb // 1024} گیگابایت"
    if mb >= 1024:
        return f"{mb / 1024:.1f} گیگابایت"
    return f"{mb} مگابایت"


def _quick_renew_keyboard(username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="♻️ تمدید فوری", callback_data=f"svc_renew:{username}"),
                InlineKeyboardButton(text="⏭ رزرو پلن بعدی", callback_data=f"svc_next:{username}"),
            ]
        ]
    )


def _detect_next_plan_started(account: VpnAccount, user_data: Dict[str, Any]) -> bool:
    """
    Detects when a previously queued `next_plan` has been consumed and started on PasarGuard.
    """
    if not account.had_next_plan:
        return False
    if _has_next_plan(user_data):
        return False

    new_status = str(user_data.get("status") or "").lower()
    if new_status not in ("active", "on_hold"):
        return False

    new_expire = str(user_data.get("expire") or "")
    new_limit = user_data.get("data_limit")
    new_used = user_data.get("used_traffic")

    expire_changed = bool(new_expire and new_expire != (account.last_expire or ""))
    limit_changed = (new_limit is not None and new_limit != account.last_data_limit)
    traffic_reset = (
        account.last_used_traffic is not None
        and new_used is not None
        and int(new_used) < int(account.last_used_traffic)
    )
    return expire_changed or limit_changed or traffic_reset


async def _send_dedup_notification(
    session: AsyncSession,
    customer: Customer,
    username: str,
    event_type: str,
    dedup_key: str,
    msg: str,
    bot: Any,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    existing = (
        await session.execute(
            select(NotificationLog).where(NotificationLog.dedup_key == dedup_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False

    sent_ok = False
    if bot and customer.telegram_id:
        try:
            await bot.send_message(
                customer.telegram_id,
                msg,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            sent_ok = True
        except Exception as exc:
            logger.warning("Failed sending %s notif to %s: %s", event_type, customer.telegram_id, exc)

    session.add(
        NotificationLog(
            customer_id=customer.id,
            pasarguard_username=username,
            event_type=event_type,
            dedup_key=dedup_key,
            message_text=msg,
            sent_ok=sent_ok,
        )
    )
    return sent_ok


async def _notify_next_plan_started(
    session: AsyncSession,
    account: VpnAccount,
    customer: Customer,
    user_data: Dict[str, Any],
    pg_client: PasarGuardClient,
    bot: Any,
) -> bool:
    new_expire = user_data.get("expire")
    new_limit = user_data.get("data_limit")
    dedup_key = f"next_plan:{account.pasarguard_username}:{new_expire}:{new_limit}"

    sub_url = pg_client.build_subscription_url(user_data)
    msg = (
        f"🚀 <b>پلن بعدی سرویس شما فعال شد!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 سرویس: <code>{account.pasarguard_username}</code>\n"
        f"📊 حجم پلن جدید: <b>{format_bytes_gb(new_limit)}</b>\n"
        f"📅 تاریخ انقضای جدید: <b>{ts_to_jalali_str(new_expire)}</b>\n"
        f"✅ وضعیت: فعال\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"نیاز به تغییر کانفیگ نیست؛ سرویس شما بدون قطعی ادامه دارد."
    )
    if sub_url:
        msg += f"\n\n🔗 لینک اشتراک:\n<code>{sub_url}</code>"

    return await _send_dedup_notification(
        session, customer, account.pasarguard_username, "next_plan_started", dedup_key, msg, bot
    )


async def _check_low_traffic_and_time_alerts(
    session: AsyncSession,
    account: VpnAccount,
    customer: Customer,
    user_data: Dict[str, Any],
    traffic_mb_thresholds: List[int],
    days_thresholds: List[int],
    bot: Any,
) -> int:
    """
    Sends deduplicated low-traffic (e.g. 1GB, 500MB, 300MB) and low-time (e.g. 3d, 1d) alerts.
    Picks the tightest crossed threshold so a sudden drop doesn't spam multiple alerts at once.
    """
    status = str(user_data.get("status") or "").lower()
    if status != "active":
        return 0

    sent_count = 0
    has_np = _has_next_plan(user_data)
    expire_val = user_data.get("expire")
    data_limit = int(user_data.get("data_limit") or 0)
    used_traffic = int(user_data.get("used_traffic") or 0)

    # 1. Low Traffic Alert (e.g., <= 1024 MB, <= 500 MB, <= 300 MB)
    if data_limit > 0 and traffic_mb_thresholds:
        remaining_bytes = max(0, data_limit - used_traffic)
        remaining_mb = remaining_bytes / (1024 ** 2)

        # Find the smallest threshold that remaining_mb has crossed (e.g. if 280MB left, trigger 300MB)
        crossed = [t for t in traffic_mb_thresholds if remaining_mb <= t]
        if crossed:
            tightest_mb = min(crossed)
            dedup_key = f"low_traffic:{account.pasarguard_username}:{expire_val}:{data_limit}:{tightest_mb}"
            np_note = (
                "\n✅ <i>پلن بعدی شما از قبل رزرو شده و پس از اتمام حجم به صورت خودکار فعال می‌شود.</i>"
                if has_np
                else "\n💡 برای جلوگیری از قطعی، همین الان سرویس خود را تمدید کنید یا پلن بعدی رزرو کنید:"
            )
            msg = (
                f"⚠️ <b>هشدار کاهش حجم سرویس</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 سرویس: <code>{account.pasarguard_username}</code>\n"
                f"📉 حجم باقی‌مانده: <b>{format_bytes_gb(remaining_bytes)}</b> (کمتر از {_format_mb_label(tightest_mb)})\n"
                f"📦 حجم کل پلن: {format_bytes_gb(data_limit)}\n"
                f"📅 انقضا: {ts_to_jalali_str(expire_val)}"
                f"{np_note}"
            )
            if await _send_dedup_notification(
                session,
                customer,
                account.pasarguard_username,
                f"low_traffic_{tightest_mb}mb",
                dedup_key,
                msg,
                bot,
                reply_markup=None if has_np else _quick_renew_keyboard(account.pasarguard_username),
            ):
                sent_count += 1

    # 2. Low Time Alert (e.g., <= 3 days, <= 1 day)
    if expire_val and days_thresholds:
        try:
            if isinstance(expire_val, str):
                exp_dt = datetime.fromisoformat(expire_val.replace("Z", "+00:00"))
            else:
                exp_dt = datetime.fromtimestamp(float(expire_val), tz=timezone.utc)
            rem_seconds = (exp_dt - datetime.now(timezone.utc)).total_seconds()
            rem_days = rem_seconds / 86400.0
            if rem_seconds > 0:
                crossed_days = [d for d in days_thresholds if rem_days <= d]
                if crossed_days:
                    tightest_day = min(crossed_days)
                    dedup_key = f"low_time:{account.pasarguard_username}:{expire_val}:{tightest_day}d"
                    np_note = (
                        "\n✅ <i>پلن بعدی شما از قبل رزرو شده و پس از پایان زمان فعال می‌شود.</i>"
                        if has_np
                        else "\n💡 برای تمدید یا رزرو پلن بعدی از دکمه‌های زیر استفاده کنید:"
                    )
                    msg = (
                        f"⏳ <b>هشدار نزدیک شدن به تاریخ انقضا</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"👤 سرویس: <code>{account.pasarguard_username}</code>\n"
                        f"📅 تاریخ انقضا: <b>{ts_to_jalali_str(expire_val)}</b> (کمتر از {tightest_day} روز باقی‌مانده)"
                        f"{np_note}"
                    )
                    if await _send_dedup_notification(
                        session,
                        customer,
                        account.pasarguard_username,
                        f"low_time_{tightest_day}d",
                        dedup_key,
                        msg,
                        bot,
                        reply_markup=None if has_np else _quick_renew_keyboard(account.pasarguard_username),
                    ):
                        sent_count += 1
        except Exception:
            pass

    return sent_count


def _update_snapshot(account: VpnAccount, user_data: Dict[str, Any]) -> None:
    account.last_status = str(user_data.get("status") or "")
    account.last_expire = str(user_data.get("expire") or "")
    account.last_data_limit = user_data.get("data_limit")
    account.last_used_traffic = user_data.get("used_traffic")
    account.had_next_plan = _has_next_plan(user_data)
    account.last_next_plan_json = (
        json.dumps(user_data.get("next_plan"), ensure_ascii=False)
        if _has_next_plan(user_data)
        else None
    )
    account.last_checked_at = datetime.now(timezone.utc)


async def check_all_accounts_for_next_plan(
    session: AsyncSession,
    pg_client: PasarGuardClient,
    bot: Any = None,
) -> int:
    """
    Polls all linked VpnAccounts against PasarGuard:
      1. Sends notification when a queued `next_plan` activates.
      2. Sends low-traffic (1GB, 500MB, 300MB, ...) and low-time (3d, 1d) alerts.
    Returns total number of notifications sent.
    """
    accounts = (await session.execute(select(VpnAccount))).scalars().all()
    if not accounts:
        return 0

    alerts_enabled = (await get_setting(session, "alerts_enabled", "true")).lower() == "true"
    traffic_thresholds = _parse_int_thresholds(
        await get_setting(session, "alert_traffic_mb_thresholds", "1024,500,300")
    )
    days_thresholds = _parse_int_thresholds(
        await get_setting(session, "alert_days_thresholds", "3,1")
    )

    notified = 0
    for account in accounts:
        try:
            user_data = await pg_client.get_user(account.pasarguard_username)
            if not user_data:
                continue

            customer = await session.get(Customer, account.customer_id)
            if customer and not customer.is_banned:
                if _detect_next_plan_started(account, user_data):
                    if await _notify_next_plan_started(session, account, customer, user_data, pg_client, bot):
                        notified += 1
                elif alerts_enabled:
                    notified += await _check_low_traffic_and_time_alerts(
                        session,
                        account,
                        customer,
                        user_data,
                        traffic_thresholds,
                        days_thresholds,
                        bot,
                    )

            _update_snapshot(account, user_data)
        except Exception as exc:
            logger.warning("Monitor check failed for %s: %s", account.pasarguard_username, exc)

    await session.commit()
    return notified


async def process_pasarguard_webhook(
    payload: Any,
    session: AsyncSession,
    pg_client: PasarGuardClient,
    bot: Any = None,
) -> int:
    """Handles optional real-time webhook events pushed from PasarGuard."""
    events = payload if isinstance(payload, list) else [payload]
    notified = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        username = ev.get("username") or (ev.get("user") or {}).get("username")
        if not username:
            continue
        account = (
            await session.execute(
                select(VpnAccount).where(VpnAccount.pasarguard_username == username)
            )
        ).scalar_one_or_none()
        if not account:
            continue
        user_data = ev.get("user") if isinstance(ev.get("user"), dict) else await pg_client.get_user(username)
        if not user_data:
            continue
        if _detect_next_plan_started(account, user_data):
            customer = await session.get(Customer, account.customer_id)
            if customer and not customer.is_banned:
                if await _notify_next_plan_started(session, account, customer, user_data, pg_client, bot):
                    notified += 1
        _update_snapshot(account, user_data)

    await session.commit()
    return notified
