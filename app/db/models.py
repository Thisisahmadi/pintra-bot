from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[Optional[int]] = mapped_column(BigInteger, unique=True, nullable=True, index=True)
    telegram_username: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    mobile: Mapped[Optional[str]] = mapped_column(String(20), unique=True, nullable=True, index=True)

    # Invite-only & Referral Tree
    referred_by_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_root: Mapped[bool] = mapped_column(Boolean, default=False)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)

    # Wallet & Free Test
    wallet_balance: Mapped[int] = mapped_column(Integer, default=0)  # Tomans
    referral_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    used_free_test: Mapped[bool] = mapped_column(Boolean, default=False)
    web_password_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    referrer: Mapped[Optional["Customer"]] = relationship(
        "Customer", remote_side=[id], back_populates="referrals"
    )
    referrals: Mapped[List["Customer"]] = relationship(
        "Customer", back_populates="referrer"
    )
    vpn_accounts: Mapped[List["VpnAccount"]] = relationship(
        "VpnAccount", back_populates="customer", cascade="all, delete-orphan"
    )
    orders: Mapped[List["Order"]] = relationship(
        "Order", back_populates="customer", cascade="all, delete-orphan"
    )


class VpnAccount(Base):
    __tablename__ = "vpn_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    pasarguard_username: Mapped[str] = mapped_column(String(128), unique=True, index=True)

    # Snapshot fields for next_plan start detection
    last_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_expire: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_data_limit: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_used_traffic: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    had_next_plan: Mapped[bool] = mapped_column(Boolean, default=False)
    last_next_plan_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    customer: Mapped["Customer"] = relationship("Customer", back_populates="vpn_accounts")


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text, default="")
    data_limit_gb: Mapped[int] = mapped_column(Integer, default=30)  # 0 = unlimited
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    price_tomans: Mapped[int] = mapped_column(Integer, default=100000)

    # Optional PasarGuard template / group bindings
    pasarguard_template_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pasarguard_group_ids: Mapped[str] = mapped_column(String(200), default="")  # comma-separated ints

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomPlanConfig(Base):
    __tablename__ = "custom_plan_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    price_per_gb: Mapped[int] = mapped_column(Integer, default=15000)      # Tomans per GB
    price_per_day: Mapped[int] = mapped_column(Integer, default=3000)      # Tomans per Day
    base_price: Mapped[int] = mapped_column(Integer, default=0)            # Optional base fee
    min_gb: Mapped[int] = mapped_column(Integer, default=5)
    max_gb: Mapped[int] = mapped_column(Integer, default=500)
    min_days: Mapped[int] = mapped_column(Integer, default=7)
    max_days: Mapped[int] = mapped_column(Integer, default=365)
    default_group_ids: Mapped[str] = mapped_column(String(200), default="")  # comma-separated PasarGuard group IDs
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    plan_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("plans.id", ondelete="SET NULL"), nullable=True)

    # Order type: new | renew_now | next_plan | free_test
    order_type: Mapped[str] = mapped_column(String(32), default="new")
    is_custom_plan: Mapped[bool] = mapped_column(Boolean, default=False)
    plan_title: Mapped[str] = mapped_column(String(200), default="")
    data_limit_gb: Mapped[int] = mapped_column(Integer, default=0)
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    target_username: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    total_tomans: Mapped[int] = mapped_column(Integer, default=0)
    wallet_used_tomans: Mapped[int] = mapped_column(Integer, default=0)
    payable_tomans: Mapped[int] = mapped_column(Integer, default=0)

    # pending | paid | provisioned | provision_failed | cancelled
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    customer: Mapped["Customer"] = relationship("Customer", back_populates="orders")
    invoice: Mapped[Optional["Invoice"]] = relationship(
        "Invoice", back_populates="order", uselist=False, cascade="all, delete-orphan"
    )


class Invoice(Base):
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), unique=True)
    invoice_code: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    authority: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True, index=True)
    trans_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    ref_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    card_pan: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    payment_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    amount_tomans: Mapped[int] = mapped_column(Integer, default=0)
    amount_rials: Mapped[int] = mapped_column(BigInteger, default=0)
    # pending | paid | failed | verification_failed
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    failed_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped["Order"] = relationship("Order", back_populates="invoice")


class NotificationLog(Base):
    __tablename__ = "notification_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[int] = mapped_column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    pasarguard_username: Mapped[str] = mapped_column(String(128), index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="next_plan_started")
    dedup_key: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    message_text: Mapped[str] = mapped_column(Text, default="")
    sent_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppSetting(Base):
    __tablename__ = "app_settings"
    __table_args__ = (UniqueConstraint("key", name="uq_app_settings_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SenderBot(Base):
    """Additional Telegram bots configured by admin to deliver bulk QR codes."""
    __tablename__ = "sender_bots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    token: Mapped[str] = mapped_column(String(255))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BulkRecipient(Base):
    """Saved Telegram recipients (e.g. resellers, team members) for bulk delivery."""
    __tablename__ = "bulk_recipients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(150))
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    telegram_username: Mapped[str] = mapped_column(String(120), default="")
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BulkBatch(Base):
    """History of bulk user creation & QR delivery batches."""
    __tablename__ = "bulk_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    template_name: Mapped[str] = mapped_column(String(150), default="")
    prefix: Mapped[str] = mapped_column(String(64), default="")
    base_username: Mapped[str] = mapped_column(String(120), default="")
    start_number: Mapped[int] = mapped_column(Integer, default=1)
    count: Mapped[int] = mapped_column(Integer, default=1)
    data_limit_gb: Mapped[int] = mapped_column(Integer, default=0)
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    status_mode: Mapped[str] = mapped_column(String(32), default="on_hold")
    usernames_json: Mapped[str] = mapped_column(Text, default="[]")
    links_json: Mapped[str] = mapped_column(Text, default="[]")
    recipient_name: Mapped[str] = mapped_column(String(150), default="")
    recipient_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    sender_bot_name: Mapped[str] = mapped_column(String(120), default="")
    created_count: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
