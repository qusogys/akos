"""Извлечение вопросов из TXT.

Принципы:
* публикуются только тексты вопросов (без номеров, вариантов A-E, ответов, пояснений);
* формулировка и язык вопроса не меняются (только нормализация пробелов);
* сомнительные фрагменты не публикуются, а возвращаются в `skipped`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from config import ALLOWED_EXTENSIONS, MAX_FILE_SIZE_BYTES, TELEGRAM_MAX_MESSAGE_LEN

MAX_QUESTIONS = 20000


class ParseError(Exception):
    """Файл нельзя принять; текст ошибки показывается владельцу."""


@dataclass
class ParseResult:
    questions: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)   # сомнительные фрагменты
    duplicates: int = 0
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- регулярки
# Позиции вариантов: A..F (латиница, кириллица, а также «похожие» буквы В/С/Е).
_OPT_CHARS = [set("AaАа"), set("BbБбВв"), set("CcВвСс"), set("DdГг"),
              set("EeДдЕе"), set("FfЕе")]
_OPTION_RE = re.compile(r"^[\(\[]?([A-Za-zА-ЯЁа-яё])(?:[\)\]]\s*|\.\s+)\S")
_NUM_RE = re.compile(r"^(?:№\s*)?(\d{1,4})\s*[\.\)]\s*(\S.*)$")
_WORD_NUM_RE = re.compile(
    r"^(?:вопрос|сұрақ|question)\s*№?\s*(\d+)\s*[\.\):\-–—]?\s*(.*)$", re.I)
_ANSWER_RE = re.compile(
    r"^(?:правильный\s+ответ|верный\s+ответ|ответы?|жауабы|жауап|дұрыс\s+жауап|"
    r"answers?|correct\s+answer|ключ|key|объяснение|пояснение|разъяснение|"
    r"комментарий|түсініктеме|explanation|comment|источник|source)\s*[:\-–—=]"
    r"|^(?:ответ|answer|жауап)\s+[\(\[]?[A-FА-Еa-f][\)\]\.]?\s*$", re.I)
_INLINE_OPTIONS_RE = re.compile(
    r"(?:(?<=\s)|^)[AaАа][\)\.]\s*\S.*?\s[BbБбВв][\)\.]\s*\S")
_INLINE_ANSWER_RE = re.compile(
    r"(?:\s|^)[\(\[]?\s*(?:правильный\s+ответ|верный\s+ответ|ответ|жауап|answer)"
    r"\s*[:\-–—]\s*\S.*$", re.I)
_HEADER_RE = re.compile(
    r"^(?:тест|вариант|раздел|глава|тема|часть|содержание|оглавление|"
    r"test|quiz|variant|section|chapter|part)\b", re.I)
_HEADER_ANY_RE = re.compile(r"\b(?:тест|вариант|test|quiz|variant)\s*№?\s*\d+\b", re.I)
_BULLET_RE = re.compile(r"^[\-–—•●▪■◦·]\s+")
_MARKS_RE = re.compile("[✅✔☑✓✗❌\u200b\u200c\u200d\ufeff\u00ad]")
_ZERO_WS = re.compile(r"\s+")


# ---------------------------------------------------------------- чтение файлов
def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ParseError("Файл похож на бинарный, а не на текстовый.")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ParseError("Не удалось определить кодировку текстового файла.")


# ---------------------------------------------------------------- разбор строк
def _clean_line(line: str) -> str:
    line = _MARKS_RE.sub("", line).replace("\xa0", " ")
    line = line.replace("**", "")
    line = _ZERO_WS.sub(" ", line).strip()
    line = re.sub(r"^\*+\s*|\s*\*+$", "", line)
    line = _BULLET_RE.sub("", line)
    return line.strip()


def _is_option(line: str, expected_pos: int) -> bool:
    if expected_pos >= len(_OPT_CHARS):
        return False
    m = _OPTION_RE.match(line)
    return bool(m and m.group(1) in _OPT_CHARS[expected_pos])


def _match_question_start(line: str) -> str | None:
    """Возвращает текст вопроса без номера, если строка начинает нумерованный вопрос."""
    m = _WORD_NUM_RE.match(line)
    if m:
        return m.group(2).strip()
    m = _NUM_RE.match(line)
    if m and not _OPTION_RE.match(line):
        return m.group(2).strip()
    return None


def _looks_like_question_end(text: str) -> bool:
    return text.rstrip().endswith(("?", ":", "…", "...", "_"))


def _finalize(text: str) -> str:
    """Убирает из текста вопроса встроенные варианты и встроенный ответ."""
    text = _ZERO_WS.sub(" ", text).strip()
    m = _INLINE_OPTIONS_RE.search(text)
    if m:
        text = text[: m.start()]
    m = _INLINE_ANSWER_RE.search(text)
    if m:
        text = text[: m.start()]
    return text.strip(" \t")


def _norm_key(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


def parse_lines(raw_lines: list[str]) -> ParseResult:
    result = ParseResult()
    lines = [_clean_line(x) for x in raw_lines]
    # строки без букв (номера страниц, разделители) отбрасываем молча,
    # но пустые оставляем: они задают границы блоков
    lines = [x if (not x or any(c.isalpha() for c in x)) else "" for x in lines]

    numbered_starts = [x for x in lines if x and _match_question_start(x) is not None]
    # Одиночный нумерованный вопрос тоже должен распознаваться (например, файл
    # содержит только «1. ...?»). Чтобы не принять за вопрос единственный
    # нумерованный вариант ответа/пункт списка, требуем явный маркер «вопрос №»
    # либо вопросительную/типичную для тестов завершающую пунктуацию.
    numbered = len(numbered_starts) >= 2
    if len(numbered_starts) == 1:
        only = numbered_starts[0]
        explicit_word = bool(_WORD_NUM_RE.match(only))
        candidate = _match_question_start(only) or ""
        numbered = explicit_word or candidate.rstrip().endswith(("?", ":", "…", "..."))

    cur: list[str] | None = None
    state = ""          # "Q" — текст вопроса, "O" — варианты, "A" — ответ/пояснение
    n_opts = 0
    blank = False

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        text = _finalize(" ".join(p for p in cur if p))
        cur = None
        if not text:
            return
        reason = None
        if len(text) < 5 or not any(c.isalpha() for c in text):
            reason = "слишком короткий фрагмент"
        elif len(text) > TELEGRAM_MAX_MESSAGE_LEN:
            reason = "длиннее лимита Telegram (4096 символов)"
        elif not numbered and not text.endswith("?"):
            if (_HEADER_RE.match(text) or _HEADER_ANY_RE.search(text)
                    or (len(text) < 60 and text.isupper())):
                reason = "похоже на заголовок"
        if reason:
            result.skipped.append(f"{text[:90]} — {reason}")
        else:
            result.questions.append(text)

    def start(text: str) -> None:
        nonlocal cur, state, n_opts
        flush()
        cur = [text] if text else []
        state, n_opts = "Q", 0

    for line in lines:
        if not line:
            blank = True
            continue

        if numbered:
            q = _match_question_start(line)
            if q is not None:
                start(q)
                blank = False
                continue

        if _ANSWER_RE.match(line):
            if cur is not None:
                state = "A"
            blank = False
            continue

        if cur is not None and state in ("Q", "O"):
            if _is_option(line, n_opts if state == "O" else 0):
                state = "O"
                n_opts += 1
                blank = False
                continue

        # обычная строка текста
        if numbered:
            if cur is not None and state == "Q" and not blank:
                cur.append(line)          # продолжение многострочного вопроса
            # иначе: заголовок, продолжение варианта или пояснения — игнорируем
            blank = False
            continue

        # --- файл без нумерации ---
        if cur is None:
            start(line)
        elif state == "Q" and not blank:
            prev = " ".join(cur).rstrip()
            if prev and not prev.endswith(("?", "!", ".", "…", ":", ";")) \
                    and line[0].islower():
                cur.append(line)          # перенос строки внутри вопроса
            else:
                start(line)
        elif state in ("O", "A") and not blank and not _looks_like_question_end(line):
            pass                          # продолжение варианта / пояснения
        else:
            start(line)
        blank = False

    flush()

    # убираем дубли внутри файла (без учёта регистра и пунктуации)
    seen: set[str] = set()
    unique: list[str] = []
    for q in result.questions:
        key = _norm_key(q)
        if key in seen:
            result.duplicates += 1
            continue
        seen.add(key)
        unique.append(q)
    result.questions = unique
    if len(result.questions) > MAX_QUESTIONS:
        raise ParseError(f"Слишком много вопросов (максимум {MAX_QUESTIONS}).")
    return result


# ---------------------------------------------------------------- точка входа
def parse_file(file_name: str, data: bytes) -> ParseResult:
    """Разбирает файл. Бросает ParseError, если файл принять нельзя."""
    ext = Path(file_name or "").suffix.lower()
    if ext != ".txt" or ext not in ALLOWED_EXTENSIONS:
        raise ParseError("Поддерживается только текстовый файл .txt (например, question.txt).")
    if not data:
        raise ParseError("Файл пустой.")
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise ParseError(
            f"Файл слишком большой (максимум {MAX_FILE_SIZE_BYTES // 1024 // 1024} МБ)."
        )

    lines = _decode_text(data).splitlines()
    result = parse_lines(lines)
    if not result.questions:
        raise ParseError("В файле не найдено ни одного вопроса.")
    return result
