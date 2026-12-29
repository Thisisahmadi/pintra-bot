from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI

from app.bot.factory import create_bot_and_dispatcher
from app.config import get_settings
from app.db.database import dispose_engine, get_session_factory, get_setting, init_db
from app.services.backup import send_backup_to_telegram
from app.services.monitor import check_all_accounts_for_next_plan
from app.services.novinopay import NovinoPayClient
from app.services.orders import reconcile_recent_pending_invoices
from app.services.pasarguard import PasarGuardClient
from app.web.routes_admin import build_admin_router
from app.web.routes_payment import router as payment_router
from app.web.routes_portal import router as portal_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("pintra-bot")


def create_app(start_background: bool = True) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_db()
        app.state.pg_client = PasarGuardClient(settings)
        app.state.novino_client = NovinoPayClient(settings)
        app.state.bot = None
        bot_task = None
        scheduler = None

        if start_background:
            bot, dp = create_bot_and_dispatcher(settings)
            app.state.bot = bot

            if bot is not None:
                logger.info("Starting Pintra Telegram Bot polling...")
                bot_task = asyncio.create_task(
                    dp.start_polling(bot, handle_signals=False)
                )
            else:
                logger.warning("BOT_TOKEN not set — running web admin panel only.")

            scheduler = AsyncIOScheduler(timezone=settings.timezone)

            async def _monitor_job():
                factory = get_session_factory()
                async with factory() as session:
                    await check_all_accounts_for_next_plan(
                        session, app.state.pg_client, bot=app.state.bot
                    )

            async def _nightly_backup_job():
                factory = get_session_factory()
                async with factory() as session:
                    enabled = (await get_setting(session, "backup_enabled", "true")).lower() == "true"
                if enabled and app.state.bot is not None:
                    await send_backup_to_telegram(app.state.bot, reason="بکاپ خودکار شبانه")

            async def _reconcile_payments_job():
                factory = get_session_factory()
                async with factory() as session:
                    count = await reconcile_recent_pending_invoices(
                        session,
                        novino_client=app.state.novino_client,
                        pg_client=app.state.pg_client,
                        bot=app.state.bot,
                    )
                    if count:
                        logger.info("Auto-verified and provisioned %d pending invoice(s).", count)

            scheduler.add_job(
                _monitor_job,
                "interval",
                seconds=max(15, settings.monitor_interval_seconds),
                id="next_plan_monitor",
                replace_existing=True,
            )
            scheduler.add_job(
                _reconcile_payments_job,
                "interval",
                seconds=90,
                id="reconcile_pending_payments",
                replace_existing=True,
            )
            if settings.backup_enabled:
                scheduler.add_job(
                    _nightly_backup_job,
                    CronTrigger(hour=settings.backup_hour, minute=settings.backup_minute, timezone=settings.timezone),
                    id="nightly_telegram_backup",
                    replace_existing=True,
                )
            scheduler.start()
            logger.info("Background scheduler started (monitor=%ss, backup=%02d:%02d).",
                        settings.monitor_interval_seconds, settings.backup_hour, settings.backup_minute)

        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if bot_task is not None:
                bot_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bot_task
            if app.state.bot is not None and hasattr(app.state.bot, "session"):
                await app.state.bot.session.close()
            await dispose_engine()

    app = FastAPI(title="Pintra Bot Admin & Gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def security_headers_middleware(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        if settings.cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    app.include_router(payment_router)
    app.include_router(portal_router)
    app.include_router(build_admin_router(prefix=settings.normalized_admin_path))
    return app
