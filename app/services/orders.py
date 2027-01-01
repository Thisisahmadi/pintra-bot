from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_setting
from app.db.models import CustomPlanConfig, Customer, Invoice, Order, Plan, VpnAccount
from app.services.novinopay import NovinoPayClient, PaymentRequestResult
from app.services.pasarguard import PasarGuardClient, PasarGuardError
from app.utils import format_plan_label_fa, format_tomans, generate_invoice_code, to_jalali_str

logger = logging.getLogger(__name__)


def order_type_label(order_type: str) -> str:
    return {
        "new": "خرید سرویس جدید",
        "renew_now": "تمدید سرویس",
        "next_plan": "رزرو پلن بعدی",
        "free_test": "تست رایگان",
        "wallet_topup": "شارژ کیف پول",
    }.get(order_type, order_type)


def format_invoice_text(
    order: Order,
    invoice: Optional[Invoice],
    brand_name: str,
    sub_url: str = "",
) -> str:
    inv_code = invoice.invoice_code if invoice else f"ORD-{order.id}"
    paid_dt = (invoice.paid_at if invoice and invoice.paid_at else order.updated_at) or datetime.now(timezone.utc)
    lines = [
        f"🧾 <b>فاکتور رسمی — {brand_name}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🔢 شماره فاکتور: <code>{inv_code}</code>",
        f"📅 تاریخ: {to_jalali_str(paid_dt)}",
        f"📦 نوع سفارش: {order_type_label(order.order_type)}",
        f"🏷 پلن: <b>{format_plan_label_fa(order.data_limit_gb, order.duration_days)}</b>",
        f"♾️ تعداد کاربر: <b>بدون محدودیت کاربر و دستگاه</b>",
    ]
    if order.target_username:
        lines.append(f"👤 نام سرویس: <code>{order.target_username}</code>")
    lines.append(f"💰 مبلغ کل: {format_tomans(order.total_tomans)}")
    if order.wallet_used_tomans > 0:
        lines.append(f"🎁 کسر از اعتبار کیف پول: {format_tomans(order.wallet_used_tomans)}")
    if order.payable_tomans > 0:
        lines.append(f"💳 پرداخت آنلاین: {format_tomans(order.payable_tomans)}")
    if invoice and invoice.ref_id:
        lines.append(f"🔑 کد پیگیری بانک (RefID): <code>{invoice.ref_id}</code>")
    if invoice and invoice.card_pan:
        lines.append(f"💳 شماره کارت: <code>{invoice.card_pan}</code>")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if order.status == "provisioned":
        lines.append("✅ وضعیت: <b>پرداخت و فعال‌سازی موفق</b>")
    elif order.status == "provision_failed":
        lines.append("⚠️ وضعیت: <b>پرداخت موفق — در انتظار فعال‌سازی توسط پشتیبانی</b>")
    if sub_url:
        lines.append(f"\n🔗 <b>لینک اشتراک شما:</b>\n<code>{sub_url}</code>")
    return "\n".join(lines)


async def create_order_and_payment(
    session: AsyncSession,
    customer: Customer,
    order_type: str,
    plan_title: str,
    data_limit_gb: int,
    duration_days: int,
    total_tomans: int,
    *,
    plan_id: Optional[int] = None,
    is_custom_plan: bool = False,
    target_username: Optional[str] = None,
    use_wallet: bool = True,
    novino_client: Optional[NovinoPayClient] = None,
) -> Tuple[Order, Invoice, Optional[PaymentRequestResult]]:
    """
    Creates Order + Invoice in DB.
    If wallet covers the full amount, payable_tomans == 0 and no gateway call is needed.
    Otherwise requests a NovinoPay payment URL.
    """
    wallet_used = 0
    if use_wallet and customer.wallet_balance > 0 and total_tomans > 0:
        wallet_used = min(customer.wallet_balance, total_tomans)

    payable = max(0, total_tomans - wallet_used)

    order = Order(
        customer_id=customer.id,
        plan_id=plan_id,
        order_type=order_type,
        is_custom_plan=is_custom_plan,
        plan_title=plan_title,
        data_limit_gb=data_limit_gb,
        duration_days=duration_days,
        target_username=target_username,
        total_tomans=total_tomans,
        wallet_used_tomans=wallet_used,
        payable_tomans=payable,
        status="pending",
    )
    session.add(order)
    await session.flush()

    invoice_code = generate_invoice_code()
    invoice = Invoice(
        order_id=order.id,
        invoice_code=invoice_code,
        amount_tomans=payable,
        amount_rials=payable * 10,
        status="paid" if payable == 0 else "pending",
        paid_at=datetime.now(timezone.utc) if payable == 0 else None,
    )
    session.add(invoice)

    if payable == 0:
        # Deduct wallet immediately when covered 100% by wallet
        customer.wallet_balance = max(0, customer.wallet_balance - wallet_used)
        order.status = "paid"
        await session.commit()
        return order, invoice, None

    settings = get_settings()
    client = novino_client or NovinoPayClient(settings)
    gateway_desc = f"سفارش {invoice_code}" + (f" - {customer.mobile}" if customer.mobile else "")
    req_res = await client.request_payment(
        amount_tomans=payable,
        invoice_code=invoice_code,
        callback_url=settings.callback_url,
        mobile=customer.mobile or "",
        name=customer.full_name or f"User {customer.id}",
        description=gateway_desc,
    )

    if req_res.success:
        invoice.authority = req_res.authority
        invoice.trans_id = req_res.trans_id
        invoice.payment_url = req_res.payment_url
    else:
        invoice.status = "failed"
        invoice.failed_reason = req_res.message
        order.status = "cancelled"
        order.error_message = req_res.message

    await session.commit()
    return order, invoice, req_res


async def fulfill_paid_order(
    session: AsyncSession,
    order: Order,
    invoice: Optional[Invoice],
    pg_client: Optional[PasarGuardClient] = None,
    bot: Any = None,
) -> Tuple[bool, str]:
    """
    Idempotently provisions a paid order on the remote PasarGuard server (Germany),
    grants first-purchase referral reward if eligible, and sends Telegram invoice.
    """
    if order.status == "provisioned":
        return True, "این سفارش قبلاً با موفقیت فعال شده است."

    customer = await session.get(Customer, order.customer_id)
    if customer is None:
        return False, "مشتری سفارش یافت نشد."

    # Deduct wallet portion if not already deducted (when payable > 0)
    if order.payable_tomans > 0 and order.wallet_used_tomans > 0 and order.status != "provision_failed":
        customer.wallet_balance = max(0, customer.wallet_balance - order.wallet_used_tomans)

    pg = pg_client or PasarGuardClient()

    # Determine PasarGuard group_ids / template_id
    group_ids: list[int] = []
    template_id: Optional[int] = None
    if order.plan_id:
        plan = await session.get(Plan, order.plan_id)
        if plan:
            group_ids = PasarGuardClient.parse_group_ids(plan.pasarguard_group_ids)
            template_id = plan.pasarguard_template_id
    elif order.is_custom_plan:
        cfg = await session.get(CustomPlanConfig, 1)
        if cfg:
            group_ids = PasarGuardClient.parse_group_ids(cfg.default_group_ids)

    sub_url = ""
    try:
        if order.order_type == "wallet_topup":
            customer.wallet_balance += int(order.total_tomans)
            order.status = "provisioned"
            order.error_message = None
            await session.commit()
            if bot and customer.telegram_id:
                try:
                    await bot.send_message(
                        customer.telegram_id,
                        f"💰 <b>کیف پول شما با موفقیت شارژ شد!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"➕ مبلغ واریزی: <b>{format_tomans(order.total_tomans)}</b>\n"
                        f"💳 موجودی فعلی کیف پول: <b>{format_tomans(customer.wallet_balance)}</b>\n"
                        f"🔑 کد پیگیری: <code>{(invoice.ref_id if invoice and invoice.ref_id else '-')}</code>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return True, "کیف پول شما با موفقیت شارژ شد."

        if order.order_type == "new":
            username = order.target_username or PasarGuardClient.generate_username("pnt")
            note = f"tg:{customer.telegram_id or ''} | mobile:{customer.mobile or ''} | {customer.full_name}"
            user_data = await pg.create_user(
                username=username,
                data_limit_gb=order.data_limit_gb,
                duration_days=order.duration_days,
                group_ids=group_ids or None,
                note=note,
            )
            order.target_username = username
            sub_url = pg.build_subscription_url(user_data or {})

            existing_acc = (
                await session.execute(
                    select(VpnAccount).where(VpnAccount.pasarguard_username == username)
                )
            ).scalar_one_or_none()
            if existing_acc is None:
                session.add(
                    VpnAccount(
                        customer_id=customer.id,
                        pasarguard_username=username,
                        last_status=str((user_data or {}).get("status") or "active"),
                        last_expire=str((user_data or {}).get("expire") or ""),
                        last_data_limit=(user_data or {}).get("data_limit"),
                        had_next_plan=bool((user_data or {}).get("next_plan")),
                    )
                )
        elif order.order_type == "renew_now":
            if not order.target_username:
                raise PasarGuardError("نام کاربری سرویس برای تمدید مشخص نشده است.")
            user_data = await pg.renew_user_now(
                username=order.target_username,
                data_limit_gb=order.data_limit_gb,
                duration_days=order.duration_days,
            )
            sub_url = pg.build_subscription_url(user_data or {})
        elif order.order_type == "next_plan":
            if not order.target_username:
                raise PasarGuardError("نام کاربری سرویس برای رزرو پلن بعدی مشخص نشده است.")
            user_data = await pg.set_next_plan(
                username=order.target_username,
                data_limit_gb=order.data_limit_gb,
                duration_days=order.duration_days,
                template_id=template_id,
            )
            sub_url = pg.build_subscription_url(user_data or {})
            acc = (
                await session.execute(
                    select(VpnAccount).where(VpnAccount.pasarguard_username == order.target_username)
                )
            ).scalar_one_or_none()
            if acc:
                acc.had_next_plan = True
        else:
            raise PasarGuardError(f"نوع سفارش نامعتبر: {order.order_type}")

        order.status = "provisioned"
        order.error_message = None

        # Referral reward on customer's first paid & provisioned order
        if customer.referred_by_id and order.total_tomans > 0:
            prev_count = (
                await session.execute(
                    select(func.count(Order.id)).where(
                        Order.customer_id == customer.id,
                        Order.status == "provisioned",
                        Order.id != order.id,
                        Order.total_tomans > 0,
                    )
                )
            ).scalar_one()
            if prev_count == 0:
                reward = int(await get_setting(session, "referral_reward_tomans", "0") or "0")
                if reward > 0:
                    referrer = await session.get(Customer, customer.referred_by_id)
                    if referrer:
                        referrer.wallet_balance += reward
                        if bot and referrer.telegram_id:
                            try:
                                await bot.send_message(
                                    referrer.telegram_id,
                                    f"🎁 تبریک! {customer.full_name} اولین خرید خود را انجام داد و مبلغ "
                                    f"<b>{format_tomans(reward)}</b> به اعتبار کیف پول شما اضافه شد.",
                                    parse_mode="HTML",
                                )
                            except Exception:
                                pass

        await session.commit()
    except Exception as exc:
        logger.exception("Provisioning failed for order %s: %s", order.id, exc)
        order.status = "provision_failed"
        order.error_message = str(exc)
        await session.commit()

        # Notify admins about provision failure
        if bot:
            for admin_id in get_settings().admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ <b>خطا در فعال‌سازی سفارش #{order.id}</b>\n"
                        f"مشتری: {customer.full_name} ({customer.mobile or '-'})\n"
                        f"مبلغ: {format_tomans(order.total_tomans)}\n"
                        f"خطا: <code>{str(exc)[:300]}</code>\n"
                        f"از پنل ادمین می‌توانید مجدداً دکمه فعال‌سازی را بزنید.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        return False, f"پرداخت تایید شد اما خطا در ارتباط با سرور پاسارگارد رخ داد: {exc}"

    # Send invoice to customer and notification to admins
    brand_name = await get_setting(session, "brand_name", "پینترا نت (Pintra)")
    inv_text = format_invoice_text(order, invoice, brand_name, sub_url=sub_url)
    if bot and customer.telegram_id:
        try:
            await bot.send_message(customer.telegram_id, inv_text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Could not send invoice to customer %s: %s", customer.telegram_id, exc)

    if bot:
        admin_msg = (
            f"💰 <b>سفارش جدید موفق (#{order.id})</b>\n"
            f"👤 مشتری: {customer.full_name} | <code>{customer.mobile or '-'}</code>\n"
            f"📦 {order_type_label(order.order_type)} — {order.plan_title}\n"
            f"🔑 سرویس: <code>{order.target_username or '-'}</code>\n"
            f"💵 مبلغ: {format_tomans(order.total_tomans)}"
        )
        if invoice and invoice.ref_id:
            admin_msg += f"\n🧾 کد پیگیری: <code>{invoice.ref_id}</code>"
        for admin_id in get_settings().admin_ids:
            try:
                await bot.send_message(admin_id, admin_msg, parse_mode="HTML")
            except Exception:
                pass

    return True, "سفارش با موفقیت پرداخت و روی سرور پاسارگارد فعال شد."


async def verify_and_fulfill_pending_invoice(
    session: AsyncSession,
    invoice: Invoice,
    *,
    novino_client: Optional[NovinoPayClient] = None,
    pg_client: Optional[PasarGuardClient] = None,
    bot: Any = None,
) -> Tuple[bool, str]:
    """
    Actively queries NovinoPay verification API for a pending/failed invoice.
    If paid (status 100/101), marks paid and immediately provisions the service.
    """
    order = await session.get(Order, invoice.order_id)
    if not order:
        return False, "سفارش مرتبط یافت نشد."
    if order.status == "provisioned":
        return True, "این سفارش قبلاً فعال شده است."
    if invoice.status == "paid":
        return await fulfill_paid_order(session, order, invoice, pg_client=pg_client, bot=bot)
    if not invoice.authority:
        return False, "این فاکتور کد رهگیری درگاه (Authority) ندارد."

    novino = novino_client or NovinoPayClient()
    vres = await novino.verify_payment(authority=invoice.authority, amount_rials=invoice.amount_rials)
    if not vres.success:
        return False, vres.message

    invoice.status = "paid"
    invoice.ref_id = vres.ref_id or invoice.trans_id or ""
    invoice.card_pan = vres.card_pan
    invoice.paid_at = datetime.now(timezone.utc)
    invoice.failed_reason = None
    order.status = "paid"
    await session.commit()

    return await fulfill_paid_order(session, order, invoice, pg_client=pg_client, bot=bot)


async def reconcile_recent_pending_invoices(
    session: AsyncSession,
    novino_client: Optional[NovinoPayClient] = None,
    pg_client: Optional[PasarGuardClient] = None,
    bot: Any = None,
    lookback_hours: int = 24,
) -> int:
    """
    Background safety net: auto-verifies pending/verification_failed invoices
    in case the user closed the browser or callback redirect failed after paying.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    invs = (
        await session.execute(
            select(Invoice).where(
                Invoice.status.in_(["pending", "verification_failed"]),
                Invoice.authority.is_not(None),
                Invoice.created_at >= cutoff,
            )
        )
    ).scalars().all()

    recovered = 0
    for inv in invs:
        try:
            ok, _ = await verify_and_fulfill_pending_invoice(
                session,
                inv,
                novino_client=novino_client,
                pg_client=pg_client,
                bot=bot,
            )
            if ok:
                recovered += 1
        except Exception as exc:
            logger.warning("Pending invoice reconcile error (%s): %s", inv.invoice_code, exc)
    return recovered
