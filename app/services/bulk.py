from __future__ import annotations

import asyncio
import io
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import qrcode
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BufferedInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import BulkBatch, SenderBot
from app.services.pasarguard import PasarGuardClient

logger = logging.getLogger(__name__)


def generate_bulk_usernames(
    prefix: str,
    base_username: str,
    start_number: int,
    count: int,
) -> List[str]:
    pfx = (prefix or "").strip()
    base = (base_username or "").strip()
    n = max(1, min(int(count), 500))
    start = int(start_number)
    return [f"{pfx}{base}{start + i}" for i in range(n)]


def make_qr_png_bytes(link: str) -> bytes:
    qr = qrcode.QRCode(box_size=10, border=4)
    qr.add_data(link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@dataclass
class BulkResult:
    batch_id: int
    created_items: List[Dict[str, str]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    sent_count: int = 0
    send_errors: List[str] = field(default_factory=list)


async def send_qr_items_with_bot(
    bot_token: str,
    chat_id: int,
    items: List[Dict[str, str]],
    plan_label: str,
    *,
    existing_bot: Any = None,
    delay_seconds: float = 0.65,
) -> Tuple[int, List[str]]:
    """
    Sends QR PNG documents + subscription links to `chat_id` using either a dedicated
    SenderBot token or an existing Bot instance (matching the user's QR sender script).
    """
    if not items:
        return 0, ["هیچ کاربری برای ارسال وجود ندارد."]

    owns_bot = existing_bot is None
    bot = existing_bot or Bot(
        token=bot_token.strip(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    sent = 0
    errors: List[str] = []
    total = len(items)
    safe_label = plan_label.replace(" ", "_") or "Plan"

    try:
        try:
            await bot.send_message(
                chat_id,
                f"⏳ Preparing <b>{total}</b> × <b>{plan_label}</b> accounts...\n\nPlease wait patiently...",
                parse_mode="HTML",
            )
        except Exception as exc:
            return 0, [f"خطا در شروع ارسال به چت {chat_id}: {exc}"]

        for idx, item in enumerate(items, 1):
            username = item.get("username", "")
            link = item.get("link", "")
            if not link:
                errors.append(f"{username}: لینک اشتراک خالی است")
                continue

            png_bytes = make_qr_png_bytes(link)
            filename = f"{safe_label}-{idx}.png"
            caption = (
                f"🔹 <b>User:</b> <code>{username}</code>\n"
                f"💾 <b>Plan:</b> {plan_label}\n\n"
                f"<code>{link}</code>"
            )
            try:
                await bot.send_document(
                    chat_id=chat_id,
                    document=BufferedInputFile(png_bytes, filename=filename),
                    caption=caption,
                    parse_mode="HTML",
                )
                sent += 1
            except Exception as exc:
                logger.warning("Bulk QR send failed for %s: %s", username, exc)
                errors.append(f"{username}: {exc}")

            if idx < total and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)

        try:
            await bot.send_message(
                chat_id,
                f"🎉 All subscription QR codes sent successfully!\n\n"
                f"📊 Total accounts: <b>{sent}/{total}</b>\n"
                f"💾 Plan: <b>{plan_label}</b>\n"
                f"🚀 Status: <b>Working perfectly</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    finally:
        if owns_bot:
            try:
                await bot.session.close()
            except Exception:
                pass

    return sent, errors


async def resolve_sender_bot(
    session: AsyncSession,
    sender_bot_id: Optional[int],
    main_bot: Any = None,
) -> Tuple[str, str, Any]:
    """Returns (sender_name, bot_token, existing_bot_or_None)."""
    if sender_bot_id:
        sb = await session.get(SenderBot, sender_bot_id)
        if sb and sb.token.strip():
            return sb.name, sb.token.strip(), None
    token = get_settings().bot_token.strip()
    return "ربات اصلی (Pintra)", token, main_bot


async def execute_bulk_create_and_send(
    session: AsyncSession,
    pg_client: PasarGuardClient,
    *,
    template_name: str,
    prefix: str,
    base_username: str,
    start_number: int,
    count: int,
    data_limit_gb: int,
    duration_days: int,
    group_ids: List[int],
    status_mode: str = "on_hold",
    note: str = "",
    recipient_chat_id: Optional[int] = None,
    recipient_name: str = "",
    sender_bot_id: Optional[int] = None,
    main_bot: Any = None,
) -> BulkResult:
    usernames = generate_bulk_usernames(prefix, base_username, start_number, count)
    created_items: List[Dict[str, str]] = []
    errors: List[str] = []

    for uname in usernames:
        try:
            user_data = await pg_client.create_user(
                username=uname,
                data_limit_gb=data_limit_gb,
                duration_days=duration_days,
                group_ids=group_ids or None,
                note=note,
                status=status_mode,
            )
            link = pg_client.build_subscription_url(user_data or {})
            created_items.append({"username": uname, "link": link})
        except Exception as exc:
            logger.warning("Bulk create failed for %s: %s", uname, exc)
            errors.append(f"{uname}: {str(exc)[:120]}")

    sender_name, sender_token, existing_bot = await resolve_sender_bot(session, sender_bot_id, main_bot=main_bot)
    plan_label = f"{data_limit_gb}GB" if data_limit_gb > 0 else (template_name or "Unlimited")

    sent_count = 0
    send_errors: List[str] = []
    if recipient_chat_id and created_items:
        if sender_token or existing_bot is not None:
            sent_count, send_errors = await send_qr_items_with_bot(
                bot_token=sender_token,
                chat_id=recipient_chat_id,
                items=created_items,
                plan_label=plan_label,
                existing_bot=existing_bot,
            )
        else:
            send_errors.append("هیچ توکن ربات فرستنده‌ای تنظیم نشده است.")

    batch = BulkBatch(
        template_name=template_name,
        prefix=prefix,
        base_username=base_username,
        start_number=start_number,
        count=len(usernames),
        data_limit_gb=data_limit_gb,
        duration_days=duration_days,
        status_mode=status_mode,
        usernames_json=json.dumps([i["username"] for i in created_items], ensure_ascii=False),
        links_json=json.dumps(created_items, ensure_ascii=False),
        recipient_name=recipient_name,
        recipient_chat_id=recipient_chat_id,
        sender_bot_name=sender_name if recipient_chat_id else "—",
        created_count=len(created_items),
        sent_count=sent_count,
        note=note,
    )
    session.add(batch)
    await session.commit()

    return BulkResult(
        batch_id=batch.id,
        created_items=created_items,
        errors=errors,
        sent_count=sent_count,
        send_errors=send_errors,
    )
