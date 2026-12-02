"""Точка входа: long polling + фоновый цикл публикации."""
from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from config import ConfigError, load_config
from database import Database
from handlers import other_router, owner_router
from publisher import Publisher

log = logging.getLogger("main")


async def main() -> None:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    db = Database(config.db_path)
    await db.connect()

    bot = Bot(token=config.bot_token)
    publisher = Publisher(bot, db, config)

    dp = Dispatcher(storage=MemoryStorage(), db=db, publisher=publisher, config=config)
    dp.include_router(owner_router)
    dp.include_router(other_router)

    async def on_startup() -> None:
        me = await bot.get_me()
        log.info("Бот запущен: @%s", me.username)
        await publisher.resume_on_startup()   # продолжаем с места остановки

    async def on_shutdown() -> None:
        log.info("Остановка...")
        await publisher.stop_for_shutdown()
        await db.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
