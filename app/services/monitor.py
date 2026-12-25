from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, NotificationLog, VpnAccount
from app.services.pasarguard import PasarGuardClient
from app.utils import format_bytes_gb, ts_to_jalali_str

logger = logging.getLogger(__name__)


def _has_next_plan(user_data: Dict[str, Any]) -> bool:
    np = user_data.get("next_plan")
    return isinstance(np, dict) and bool(np)


def _detect_next_plan_started(account: VpnAccount, user_data: Dict[str, Any]) -> bool:
    """
    Detects when a previously queued `next_plan` has been consumed and started on PasarGuard.
    Conditions:
      - Previously `account.had_next_plan` was True
      - Now `user_data.get("next_plan")` is empty/None
      - User is active and either expiry changed or used_traffic reset or data_limit changed.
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

    existing = (
        await session.execute(
            select(NotificationLog).where(NotificationLog.dedup_key == dedup_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False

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

    sent_ok = False
    if bot and customer.telegram_id:
        try:
            await bot.send_message(customer.telegram_id, msg, parse_mode="HTML")
            sent_ok = True
        except Exception as exc:
            logger.warning("Failed sending next_plan notif to %s: %s", customer.telegram_id, exc)

    session.add(
        NotificationLog(
            customer_id=customer.id,
            pasarguard_username=account.pasarguard_username,
            event_type="next_plan_started",
            dedup_key=dedup_key,
            message_text=msg,
            sent_ok=sent_ok,
        )
    )
    return sent_ok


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
    Polls all linked VpnAccounts against PasarGuard and sends notifications
    whenever a queued next_plan activates. Returns number of notifications sent.
    """
    accounts = (await session.execute(select(VpnAccount))).scalars().all()
    if not accounts:
        return 0

    notified = 0
    for account in accounts:
        try:
            user_data = await pg_client.get_user(account.pasarguard_username)
            if not user_data:
                continue

            if _detect_next_plan_started(account, user_data):
                customer = await session.get(Customer, account.customer_id)
                if customer and not customer.is_banned:
                    if await _notify_next_plan_started(session, account, customer, user_data, pg_client, bot):
                        notified += 1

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
