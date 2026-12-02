"""Разбор TXT: один блок = один вопрос вместе с вариантами ответов."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from config import ALLOWED_EXTENSIONS, MAX_FILE_SIZE_BYTES, TELEGRAM_MAX_MESSAGE_LEN

MAX_QUESTIONS = 20000
_NUMBER_PREFIX = re.compile(r"^\s*(?:вопрос|сұрақ|question)?\s*№?\s*\d{1,4}\s*[.)]\s*", re.I)
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_SPACE = re.compile(r"[ \t]+")


class ParseError(Exception):
    """Файл нельзя принять; текст ошибки показывается владельцу."""


@dataclass
class ParseResult:
    questions: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    duplicates: int = 0
    warnings: list[str] = field(default_factory=list)


def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ParseError("Файл похож на бинарный, а не на текстовый.")
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ParseError("Не удалось определить кодировку TXT-файла.")


def _clean_line(line: str) -> str:
    line = _ZERO_WIDTH.sub("", line).replace("\xa0", " ")
    return _SPACE.sub(" ", line).strip()


def _is_numbered_question(line: str) -> bool:
    """Нумерованный вопрос; строки вариантов A), B), C) сюда не попадают."""
    return bool(_NUMBER_PREFIX.match(line) and not re.match(
        r"^\s*[A-FА-Е]\s*[.)]", line, re.I
    ))


def parse_lines(raw_lines: list[str]) -> ParseResult:
    """Сохраняет вопрос и варианты в одном сообщении; пустая строка разделяет блоки."""
    result = ParseResult()
    blocks: list[list[str]] = []
    current: list[str] = []

    for raw in raw_lines:
        line = _clean_line(raw)
        if not line:
            if current:
                blocks.append(current)
                current = []
            continue

        # Если автор не оставил пустую строку, новый нумерованный вопрос
        # всё равно начинает новый блок.
        if current and _is_numbered_question(line):
            blocks.append(current)
            current = []
        current.append(line)

    if current:
        blocks.append(current)

    seen: set[str] = set()
    for block in blocks:
        # Убираем нумерацию только у первой строки вопроса.
        block[0] = _NUMBER_PREFIX.sub("", block[0], count=1).strip()
        text = "\n".join(line for line in block if line).strip()
        if not text:
            continue
        if len(text) > TELEGRAM_MAX_MESSAGE_LEN:
            result.skipped.append(f"{text[:90]} — длиннее лимита Telegram (4096 символов)")
            continue
        if len(block[0]) < 3 or not any(ch.isalpha() for ch in block[0]):
            result.skipped.append(f"{text[:90]} — не удалось определить текст вопроса")
            continue

        # Дедупликация по всему блоку, чтобы не потерять варианты.
        key = re.sub(r"\s+", " ", text.casefold()).strip()
        if key in seen:
            result.duplicates += 1
            continue
        seen.add(key)
        result.questions.append(text)

    if len(result.questions) > MAX_QUESTIONS:
        raise ParseError(f"Слишком много вопросов (максимум {MAX_QUESTIONS}).")
    return result


def parse_file(file_name: str, data: bytes) -> ParseResult:
    """Принимает только TXT и разбирает его на блоки вопрос+варианты."""
    if Path(file_name or "").suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ParseError("Поддерживается только текстовый файл .txt.")
    if not data:
        raise ParseError("Файл пустой.")
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise ParseError(f"Файл слишком большой (максимум {MAX_FILE_SIZE_BYTES // 1024 // 1024} МБ).")
    result = parse_lines(_decode_text(data).splitlines())
    if not result.questions:
        raise ParseError("В файле не найдено ни одного вопроса.")
    return result
