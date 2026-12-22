from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from config import load_settings
from db import Database
from handlers import admin_router, user_router


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logger = logging.getLogger("main")

    settings = load_settings(require_token=True)
    if not settings.admin_ids:
        logger.warning(
            "ADMIN_IDS is empty! No user will be able to access /admin or approve top-ups / 2FA."
        )

    db = Database(settings.database_path)
    await db.connect(
        default_settings={
            "card_number": settings.default_card_number,
            "card_holder": settings.default_card_holder,
            "support_username": settings.default_support_username,
            "min_topup": str(settings.default_min_topup),
        }
    )

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())

    # Inject shared dependencies into all handlers
    dp["db"] = db
    dp["settings"] = settings

    # Admin router first so /admin and admin callbacks match cleanly
    dp.include_router(admin_router)
    dp.include_router(user_router)

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="شروع و منوی اصلی"),
            BotCommand(command="admin", description="پنل مدیریت (مخصوص ادمین)"),
        ]
    )

    logger.info("Starting Windscribe Shop Bot...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
