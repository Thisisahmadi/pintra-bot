from __future__ import annotations

from pathlib import Path
from typing import AsyncGenerator, Dict

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.models import AppSetting, Base, CustomPlanConfig

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

DEFAULT_SETTINGS: Dict[str, str] = {
    "brand_name": "پینترا نت (Pintra)",
    "welcome_text": (
        "سلام به ربات پینترا نت خوش اومدی 👋\n\n"
        "♾️ <b>تمامی سرویس‌های ما بدون محدودیت تعداد کاربر و دستگاه هستند</b> — "
        "می‌تونی همزمان روی گوشی، لپ‌تاپ و تبلت استفاده کنی.\n\n"
        "📌 از منوی زیر می‌تونی سرویس بخری، تمدید کنی و وضعیت اشتراکت رو لحظه‌ای ببینی:"
    ),
    "support_text": "💬 برای ارتباط با پشتیبانی به آیدی @PintraSupport پیام بدهید.",
    "guide_text": (
        "📚 راهنمای اتصال:\n\n"
        "1️⃣ لینک اشتراک (Subscription) خود را از بخش «سرویس‌ها» کپی کنید.\n"
        "2️⃣ در اپلیکیشن V2rayNG (اندروید)، Streisand / V2Box (آیفون) یا Hiddify وارد کنید.\n"
        "3️⃣ روی Update Subscription بزنید و متصل شوید."
    ),
    "invite_only_enabled": "true",
    "referral_reward_tomans": "20000",
    "free_test_enabled": "true",
    "free_test_gb": "1",
    "free_test_hours": "24",
    "free_test_group_ids": "",
    "backup_enabled": "true",
    "backup_hour": "3",
    "backup_minute": "0",
    "alerts_enabled": "true",
    "alert_traffic_mb_thresholds": "1024,500,300",
    "alert_days_thresholds": "3,1",
}


def get_engine() -> AsyncEngine:
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        if "sqlite" in settings.database_url:
            db_path: Path = settings.sqlite_file_path
            db_path.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_async_engine(
            settings.database_url,
            echo=False,
            future=True,
        )
        _session_factory = async_sessionmaker(
            _engine, class_=AsyncSession, expire_on_commit=False
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        get_engine()
    assert _session_factory is not None
    return _session_factory


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


async def init_db() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Safe lightweight migration for existing SQLite deployments
        if "sqlite" in str(engine.url):
            cols = [row[1] for row in (await conn.execute(text("PRAGMA table_info(customers)"))).fetchall()]
            if "web_password_hash" not in cols:
                await conn.execute(text("ALTER TABLE customers ADD COLUMN web_password_hash VARCHAR(255)"))

    factory = get_session_factory()
    async with factory() as session:
        # Ensure CustomPlanConfig singleton row exists
        cfg = await session.get(CustomPlanConfig, 1)
        if cfg is None:
            session.add(CustomPlanConfig(id=1))

        # Ensure default app settings exist
        existing_rows = (await session.execute(select(AppSetting))).scalars().all()
        existing_keys = {r.key for r in existing_rows}
        for k, v in DEFAULT_SETTINGS.items():
            if k not in existing_keys:
                session.add(AppSetting(key=k, value=v))
        await session.commit()


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def get_setting(session: AsyncSession, key: str, default: str = "") -> str:
    row = (await session.execute(select(AppSetting).where(AppSetting.key == key))).scalar_one_or_none()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row.value


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = (await session.execute(select(AppSetting).where(AppSetting.key == key))).scalar_one_or_none()
    if row is None:
        session.add(AppSetting(key=key, value=str(value)))
    else:
        row.value = str(value)
    await session.commit()


async def get_all_settings(session: AsyncSession) -> Dict[str, str]:
    rows = (await session.execute(select(AppSetting))).scalars().all()
    data = dict(DEFAULT_SETTINGS)
    for r in rows:
        data[r.key] = r.value
    return data
