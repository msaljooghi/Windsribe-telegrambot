from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    ErrorEvent,
)

from config import load_settings
from db import Database, SQLiteStorage
from handlers import admin_router, user_router
from handlers.admin import cancel_background_tasks
from handlers.user import cancel_user_background_tasks

logger = logging.getLogger("main")


async def handle_global_error(event: ErrorEvent) -> bool:
    update = event.update
    update_id = getattr(update, "update_id", None)
    exc = event.exception

    if isinstance(exc, TelegramForbiddenError):
        logger.info("Bot forbidden by user during update_id=%s", update_id)
        return True

    logger.exception(
        "Unhandled error while processing update_id=%s", update_id, exc_info=exc
    )

    # Notify user gently without leaking internal details, secrets, or tracebacks
    try:
        if update is not None and update.callback_query is not None:
            await update.callback_query.answer(
                "⚠️ خطایی رخ داد. لطفاً دوباره تلاش کنید یا با پشتیبانی تماس بگیرید.",
                show_alert=True,
            )
        elif update is not None and update.message is not None:
            await update.message.answer(
                "⚠️ خطای غیرمنتظره‌ای رخ داد. لطفاً دوباره تلاش کنید یا با پشتیبانی تماس بگیرید."
            )
    except TelegramAPIError:
        logger.warning("Failed to send global error notice for update_id=%s", update_id)
    except Exception:
        logger.warning("Unexpected error while notifying user for update_id=%s", update_id)

    return True


async def configure_bot_commands(bot: Bot, admin_ids: frozenset[int]) -> None:
    """Expose only /start to regular users and /admin exclusively to admins."""
    user_commands = [
        BotCommand(command="start", description="شروع و منوی اصلی"),
    ]
    admin_commands = [
        BotCommand(command="start", description="شروع و منوی اصلی"),
        BotCommand(command="admin", description="پنل مدیریت"),
    ]

    await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
    await bot.set_my_commands(user_commands, scope=BotCommandScopeAllPrivateChats())

    for admin_id in sorted(admin_ids):
        try:
            await bot.set_my_commands(
                admin_commands, scope=BotCommandScopeChat(chat_id=admin_id)
            )
        except TelegramAPIError:
            logger.warning(
                "Could not set admin commands for chat_id=%s (admin may not have started the bot yet)",
                admin_id,
            )


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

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
    dp = Dispatcher(storage=SQLiteStorage(db), events_isolation=SimpleEventIsolation())

    # Inject shared dependencies into all handlers
    dp["db"] = db
    dp["settings"] = settings

    # Global error handler keeps polling alive and avoids leaking internal details
    dp.error.register(handle_global_error)

    # Admin router first so /admin and admin callbacks match cleanly
    dp.include_router(admin_router)
    dp.include_router(user_router)

    await configure_bot_commands(bot, settings.admin_ids)

    logger.info("Starting Windscribe Shop Bot...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await cancel_background_tasks()
        await cancel_user_background_tasks()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
