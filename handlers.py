"""Обработчики команд и файлов. Все административные действия — только для владельца."""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State as FsmState, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import ALLOWED_EXTENSIONS, MAX_FILE_SIZE_BYTES, Config
from database import Database, State
from file_parser import ParseError, ParseResult, parse_file
from publisher import Publisher

log = logging.getLogger(__name__)

owner_router = Router(name="owner")
other_router = Router(name="others")


class Upload(StatesGroup):
    waiting_file = FsmState()


class IsOwner(BaseFilter):
    """Проверка Telegram ID при КАЖДОМ административном действии."""

    async def __call__(self, event: Message | CallbackQuery, config: Config) -> bool:
        user = event.from_user
        if user is None or user.id != config.owner_id:
            return False
        if isinstance(event, Message):
            return event.chat.type == "private"
        return True


owner_router.message.filter(IsOwner())
owner_router.callback_query.filter(IsOwner())


# ------------------------------------------------------------------ утилиты
def _fmt_dt(dt: datetime, config: Config) -> str:
    return dt.astimezone(config.timezone).strftime("%d.%m.%Y %H:%M:%S")


def _fmt_status(state: State, running: bool, config: Config) -> str:
    if not state.has_list:
        return "Список вопросов не загружен. Отправьте /file."

    if state.finished:
        mode = "остановлена — вопросы закончились ✅"
    elif state.active and running:
        mode = "включена ▶️"
    else:
        mode = "выключена ⏸"

    if state.finished:
        nxt = "—"
    elif state.active and running:
        left = None
        if state.next_publish_at:
            left = (state.next_publish_at - datetime.now(timezone.utc)).total_seconds()
        if left is not None and left > 0:
            nxt = f"через {int(left)} сек. ({_fmt_dt(state.next_publish_at, config)})"
        else:
            nxt = "в ближайшие секунды"
    else:
        nxt = "— (публикация выключена)"

    return (
        "Статус бота\n\n"
        f"Публикация: {mode}\n"
        f"Загружено вопросов: {state.total}\n"
        f"Опубликовано: {state.published}\n"
        f"Осталось: {state.remaining}\n"
        f"Следующая публикация: {nxt}\n"
        f"Файл: {state.file_name or 'имя недоступно'}"
    )


def _fmt_upload_result(result: ParseResult, file_name: str) -> str:
    parts = [
        "Файл успешно загружен!",
        f"Найдено вопросов: {len(result.questions)}",
        "Статус: готов к запуску.",
        "Для начала публикации отправьте /on.",
    ]
    text = "\n\n".join(parts)
    notes: list[str] = []
    if result.duplicates:
        notes.append(f"Удалено повторяющихся вопросов: {result.duplicates}.")
    if result.skipped:
        notes.append(
            f"Не удалось надёжно определить {len(result.skipped)} фрагм. — "
            "они НЕ будут опубликованы. Примеры:\n"
            + "\n".join(f"• {s}" for s in result.skipped[:5])
        )
    notes.extend(result.warnings)
    if notes:
        text += "\n\nВнимание:\n" + "\n\n".join(notes)
    return text[:4000]


def _safe_name(name: str | None) -> str:
    return (Path(name or "").name or "файл без имени")[:100]


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Заменить список", callback_data="replace:yes"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="replace:no"),
    ]])


# ------------------------------------------------------------------ команды владельца
@owner_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Бот публикации вопросов по истории Казахстана.\n\n"
        "/file — загрузить TXT-файл с вопросами и вариантами ответов\n"
        "/on — начать / продолжить публикацию\n"
        "/off — остановить публикацию\n"
        "/status — состояние бота\n"
        "/cancel — отменить загрузку файла"
    )


@owner_router.message(Command("file"))
async def cmd_file(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Upload.waiting_file)
    exts = ", ".join(sorted(ALLOWED_EXTENSIONS))
    await message.answer(
        f"Пришлите файл с вопросами ({exts}; до {MAX_FILE_SIZE_BYTES // 1024 // 1024} МБ) "
        "как документ.\nДля отмены — /cancel."
    )


@owner_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено. Текущий список вопросов не изменён.")


@owner_router.message(Command("status"))
async def cmd_status(message: Message, db: Database, publisher: Publisher,
                     config: Config) -> None:
    state = await db.get_state()
    await message.answer(_fmt_status(state, publisher.running, config))


@owner_router.message(Command("on"))
async def cmd_on(message: Message, bot: Bot, db: Database, publisher: Publisher,
                 config: Config) -> None:
    state = await db.get_state()
    if not state.has_list:
        await message.answer("Нет загруженных вопросов. Сначала отправьте /file.")
        return
    if state.finished:
        await message.answer(
            "Вопросы из текущего файла уже закончились — старый список "
            "заново не запускается.\nЗагрузите новый файл командой /file."
        )
        return
    if publisher.running:
        await message.answer("Публикация уже запущена.\n\n" + _fmt_status(state, True, config))
        return

    # проверяем, что бот может публиковать в канал
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(config.channel_id, me.id)
    except TelegramAPIError as exc:
        await message.answer(
            f"Не удалось проверить доступ бота к каналу: {exc}\n"
            "Проверьте CHANNEL_ID и что бот добавлен в канал."
        )
        return
    can_post = member.status == "creator" or (
        member.status == "administrator" and getattr(member, "can_post_messages", False)
    )
    if not can_post:
        await message.answer(
            "У бота нет права публиковать сообщения в канале. Сделайте его "
            "администратором с правом «Публикация сообщений» и повторите /on."
        )
        return

    if await publisher.start():
        state = await db.get_state()
        await message.answer(
            f"Публикация запущена ▶️\nСледующий вопрос: №{state.published + 1} "
            f"из {state.total}. Интервал: {config.interval} сек."
        )
    else:
        await message.answer("Не удалось запустить публикацию. Проверьте /status.")


@owner_router.message(Command("off"))
async def cmd_off(message: Message, db: Database, publisher: Publisher) -> None:
    await publisher.stop()
    state = await db.get_state()
    await message.answer(
        "Публикация остановлена ⏸. Прогресс сохранён: "
        f"опубликовано {state.published} из {state.total}.\n"
        "Для продолжения отправьте /on."
    )


# ------------------------------------------------------------------ загрузка файла
@owner_router.message(Upload.waiting_file, F.document)
async def on_document(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    doc = message.document
    name = _safe_name(doc.file_name)
    ext = Path(name).suffix.lower()

    if ext not in ALLOWED_EXTENSIONS:
        await message.answer(
            "Формат не поддерживается. Допустимы: "
            + ", ".join(sorted(ALLOWED_EXTENSIONS))
            + ".\nПришлите другой файл или /cancel."
        )
        return
    if doc.file_size and doc.file_size > MAX_FILE_SIZE_BYTES:
        await message.answer(
            f"Файл слишком большой (максимум {MAX_FILE_SIZE_BYTES // 1024 // 1024} МБ)."
        )
        return

    buf = io.BytesIO()  # файл остаётся в памяти и не пишется на диск
    try:
        await bot.download(doc, destination=buf)
    except TelegramAPIError as exc:
        log.warning("Ошибка скачивания файла: %s", exc)
        await message.answer("Не удалось скачать файл из Telegram. Попробуйте ещё раз.")
        return

    try:
        result = await asyncio.to_thread(parse_file, name, buf.getvalue())
    except ParseError as exc:
        await message.answer(f"Файл не принят: {exc}\n\nТекущий список вопросов не изменён.")
        return
    except Exception:  # noqa: BLE001
        log.exception("Сбой при разборе файла")
        await message.answer("Непредвиденная ошибка при разборе файла. "
                             "Текущий список вопросов не изменён.")
        return

    current = await db.get_state()
    if current.has_list and not current.finished:
        # есть незавершённый список — без подтверждения не заменяем
        await state.set_state(None)
        await state.update_data(pending=(name, result))
        await message.answer(
            f"В новом файле найдено вопросов: {len(result.questions)}.\n\n"
            f"Текущий список ещё не закончен: опубликовано {current.published} "
            f"из {current.total}. При замене прогресс будет потерян, публикация "
            "остановится, а новый список начнёт публиковаться только после /on.\n\n"
            "Заменить?",
            reply_markup=_confirm_kb(),
        )
        return

    await db.replace_questions(name, result.questions)
    await state.clear()
    await message.answer(_fmt_upload_result(result, name))


@owner_router.message(Upload.waiting_file)
async def on_wrong_content(message: Message) -> None:
    await message.answer("Жду TXT-файл с вопросами и вариантами ответов. Для отмены — /cancel.")


@owner_router.message(F.document)
async def on_document_without_command(message: Message) -> None:
    await message.answer("Чтобы загрузить вопросы, сначала отправьте команду /file.")


@owner_router.callback_query(F.data.in_({"replace:yes", "replace:no"}))
async def on_replace_decision(call: CallbackQuery, state: FSMContext, db: Database,
                              publisher: Publisher) -> None:
    data = await state.get_data()
    pending = data.get("pending")
    await call.answer()
    if call.message:
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass

    if call.data == "replace:no":
        await state.clear()
        await call.message.answer("Замена отменена. Текущий список сохранён.")
        return
    if not pending:
        await call.message.answer("Данные устарели. Отправьте /file и загрузите файл заново.")
        return

    name, result = pending
    await publisher.stop()                      # дожидаемся завершения отправки
    await db.replace_questions(name, result.questions)
    await state.clear()
    await call.message.answer(_fmt_upload_result(result, name))


# ------------------------------------------------------------------ все остальные
@other_router.message(F.text.startswith("/"))
async def deny_commands(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    log.warning("Отказано в команде пользователю %s", uid)
    if message.chat.type == "private":
        await message.answer("⛔ Этот бот приватный. Команды доступны только владельцу.")


@other_router.callback_query()
async def deny_callbacks(call: CallbackQuery) -> None:
    await call.answer("Нет доступа", show_alert=True)
