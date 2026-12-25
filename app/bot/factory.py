from __future__ import annotations

from typing import Optional, Tuple

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot.handlers import menu, onboarding, shop
from app.config import Settings, get_settings


def create_bot_and_dispatcher(settings: Optional[Settings] = None) -> Tuple[Optional[Bot], Dispatcher]:
    cfg = settings or get_settings()
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(onboarding.router)
    dp.include_router(shop.router)
    dp.include_router(menu.router)

    if not cfg.bot_token.strip():
        return None, dp

    bot = Bot(
        token=cfg.bot_token.strip(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    return bot, dp
