"""Конфигурация бота. Все секреты берутся только из переменных окружения."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

# Интервал между публикациями — строго 120 секунд (по ТЗ, не настраивается).
PUBLISH_INTERVAL_SECONDS = 120

# Ограничения на загружаемые файлы.
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 МБ
ALLOWED_EXTENSIONS = frozenset({".txt"})

# Лимит Telegram на длину текстового сообщения.
TELEGRAM_MAX_MESSAGE_LEN = 4096


class ConfigError(RuntimeError):
    """Ошибка конфигурации (не задана или неверна переменная окружения)."""


@dataclass(frozen=True)
class Config:
    bot_token: str
    channel_id: int | str
    owner_id: int
    db_path: Path
    timezone: ZoneInfo
    log_level: str
    interval: int = PUBLISH_INTERVAL_SECONDS


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(
            f"Не задана переменная окружения {name}. "
            f"См. .env.example и README.md."
        )
    return value


def load_config() -> Config:
    load_dotenv()  # локально читает .env; на хостинге переменные приходят из панели

    bot_token = _required("BOT_TOKEN")

    raw_channel = _required("CHANNEL_ID")
    if re.fullmatch(r"-?\d+", raw_channel):
        channel_id: int | str = int(raw_channel)
    elif raw_channel.startswith("@"):
        channel_id = raw_channel
    else:
        raise ConfigError(
            "CHANNEL_ID должен быть числом (например -1001234567890) "
            "или @username публичного канала."
        )

    raw_owner = _required("OWNER_ID")
    if not re.fullmatch(r"\d+", raw_owner):
        raise ConfigError("OWNER_ID должен быть числом (ваш Telegram ID).")
    owner_id = int(raw_owner)

    tz_name = os.getenv("TIMEZONE", "Asia/Almaty").strip() or "Asia/Almaty"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Неизвестный часовой пояс TIMEZONE={tz_name!r}") from exc

    return Config(
        bot_token=bot_token,
        channel_id=channel_id,
        owner_id=owner_id,
        db_path=Path(os.getenv("DB_PATH", "data/bot.db").strip() or "data/bot.db"),
        timezone=tz,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
