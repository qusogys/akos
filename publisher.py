"""Цикл публикации вопросов в канал.

Гарантии:
* одновременно работает ровно одна задача публикации (lock + проверка task);
* следующий вопрос не берётся, пока предыдущий не отправлен успешно;
* прогресс пишется в БД сразу после успешной отправки (атомарно, с проверкой индекса);
* при временных ошибках Telegram — повтор того же вопроса с паузой;
* при постоянных ошибках (нет прав, неверный CHANNEL_ID) публикация ставится на паузу
  и владелец получает уведомление; прогресс сохраняется;
* после последнего вопроса публикация останавливается, владельцу уходит уведомление.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions

from config import Config
from database import Database, State

log = logging.getLogger(__name__)

_PERMANENT_ERRORS = (
    TelegramForbiddenError,
    TelegramBadRequest,
    TelegramNotFound,
    TelegramUnauthorizedError,
)
_NOTIFY_AFTER_FAILED_ATTEMPTS = 5


class Publisher:
    def __init__(self, bot: Bot, db: Database, config: Config) -> None:
        self._bot = bot
        self._db = db
        self._cfg = config
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._bg: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------ управление
    async def start(self) -> bool:
        """Запускает цикл. False — если запускать нечего или он уже запущен."""
        async with self._lock:
            if self.running:
                return False
            state = await self._db.get_state()
            if not state.has_list or state.finished:
                return False
            await self._db.set_active(True)
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._run(self._stop), name="publisher")
            return True

    async def stop(self) -> None:
        """Останавливает цикл. Ждёт завершения уже начатой отправки,
        поэтому после возврата гарантированно нет «висящих» публикаций."""
        async with self._lock:
            task = self._task
            if task is not None and not task.done():
                self._stop.set()
                await task
            self._task = None
            await self._db.set_active(False)

    async def stop_for_shutdown(self) -> None:
        """Остановка процесса: цикл завершается, но флаг active в БД сохраняется,
        чтобы после перезапуска публикация продолжилась сама."""
        async with self._lock:
            task = self._task
            if task is not None and not task.done():
                self._stop.set()
                await task
            self._task = None

    async def resume_on_startup(self) -> None:
        """Вызывается при старте приложения: восстанавливает состояние из БД."""
        state = await self._db.get_state()
        if state.finished and not state.finish_notified:
            # уведомление не дошло до перезапуска — отправляем в фоне
            self._bg = asyncio.create_task(self._notify_finished(state))
        if state.active and not state.finished and state.has_list:
            log.info("Восстановление публикации: опубликовано %s из %s",
                     state.published, state.total)
            await self.start()
            await self._notify_owner(
                f"Бот перезапущен. Публикация продолжена с вопроса "
                f"№{state.published + 1} из {state.total}."
            )

    # ------------------------------------------------------------ основной цикл
    async def _run(self, stop: asyncio.Event) -> None:
        log.info("Цикл публикации запущен")
        try:
            while not stop.is_set():
                state = await self._db.get_state()
                if not state.active or state.finished or not state.has_list:
                    return

                delay = self._delay_until_next(state)
                if delay > 0:
                    if await self._sleep(stop, delay):
                        return
                    continue  # перечитываем состояние после ожидания

                idx = state.next_index
                text = await self._db.get_question(idx)
                if text is None:
                    await self._pause(f"В базе не найден вопрос с индексом {idx}.")
                    return

                sent = await self._send_with_retry(stop, text, idx)
                if sent is None:      # остановлено владельцем до отправки
                    return
                if sent is False:     # постоянная ошибка, уже обработана
                    return

                next_at = datetime.now(timezone.utc) + timedelta(seconds=self._cfg.interval)
                if not await self._db.mark_published(idx, next_at):
                    log.warning("Вопрос %s уже зафиксирован как опубликованный", idx)
                    continue
                log.info("Опубликован вопрос %s", idx + 1)

                state = await self._db.get_state()
                if state.finished:
                    await self._notify_finished(state)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Непредвиденная ошибка цикла публикации")
            try:
                await self._pause(f"Внутренняя ошибка: {exc!r}")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось поставить публикацию на паузу")
        finally:
            log.info("Цикл публикации завершён")

    def _delay_until_next(self, state: State) -> float:
        if state.next_publish_at is None:
            return 0.0
        left = (state.next_publish_at - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(left, float(self._cfg.interval)))

    @staticmethod
    async def _sleep(stop: asyncio.Event, seconds: float) -> bool:
        """Спит, но просыпается по /off. True — если запрошена остановка."""
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    # ------------------------------------------------------------ отправка
    async def _send_with_retry(self, stop: asyncio.Event, text: str, idx: int) -> bool | None:
        attempt = 0
        notified = False
        while True:
            if stop.is_set():
                return None
            try:
                await self._bot.send_message(
                    chat_id=self._cfg.channel_id,
                    text=text,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                return True
            except TelegramRetryAfter as exc:
                delay = float(exc.retry_after) + 1
                log.warning("Flood control, ждём %s с", delay)
            except _PERMANENT_ERRORS as exc:
                log.error("Постоянная ошибка отправки вопроса %s: %s", idx + 1, exc)
                await self._pause(
                    f"Telegram отклонил отправку вопроса №{idx + 1}: {exc}\n\n"
                    "Проверьте, что бот — администратор канала с правом публикации, "
                    "а CHANNEL_ID указан верно."
                )
                return False
            except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError,
                    TelegramAPIError) as exc:
                delay = float(min(5 * 2 ** attempt, 60))
                log.warning("Временная ошибка отправки (попытка %s): %s", attempt + 1, exc)

            attempt += 1
            if attempt >= _NOTIFY_AFTER_FAILED_ATTEMPTS and not notified:
                notified = True
                await self._notify_owner(
                    f"Не удаётся отправить вопрос №{idx + 1} в канал "
                    f"({attempt} неудачных попыток). Бот продолжает пробовать. "
                    "Вопрос не считается опубликованным."
                )
            if await self._sleep(stop, delay):
                return None

    # ------------------------------------------------------------ уведомления
    async def _pause(self, reason: str) -> None:
        await self._db.set_active(False)
        await self._notify_owner(
            "Публикация остановлена.\n\n" + reason +
            "\n\nПрогресс сохранён. После устранения причины отправьте /on."
        )

    async def _notify_owner(self, text: str) -> bool:
        try:
            await self._bot.send_message(chat_id=self._cfg.owner_id, text=text)
            return True
        except TelegramAPIError as exc:
            log.error("Не удалось отправить сообщение владельцу: %s", exc)
            return False

    async def _notify_finished(self, state: State) -> None:
        text = (
            "Все вопросы закончились!\n\n"
            f"Всего вопросов: {state.total}\n\n"
            f"Опубликовано: {state.published}\n\n"
            "Публикация автоматически остановлена.\n\n"
            "Чтобы продолжить работу, отправьте новый файл командой /file, "
            "а затем запустите публикацию командой /on."
        )
        for attempt in range(5):
            if await self._notify_owner(text):
                await self._db.set_finish_notified(True)
                return
            await asyncio.sleep(min(5 * 2 ** attempt, 60))
        log.error("Уведомление об окончании не доставлено; будет повтор при перезапуске")
