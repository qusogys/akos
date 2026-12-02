"""SQLite-хранилище: вопросы текущего файла и состояние публикации.

Используется стандартный sqlite3, вызовы выполняются в отдельном потоке
(asyncio.to_thread), все операции сериализованы блокировкой.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    file_name         TEXT,
    total             INTEGER NOT NULL DEFAULT 0,
    published         INTEGER NOT NULL DEFAULT 0,
    next_index        INTEGER NOT NULL DEFAULT 0,
    active            INTEGER NOT NULL DEFAULT 0,
    finished          INTEGER NOT NULL DEFAULT 0,
    finish_notified   INTEGER NOT NULL DEFAULT 1,
    last_published_at TEXT,
    next_publish_at   TEXT,
    uploaded_at       TEXT
);
CREATE TABLE IF NOT EXISTS questions (
    idx  INTEGER PRIMARY KEY,
    text TEXT NOT NULL
);
INSERT OR IGNORE INTO meta (id) VALUES (1);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _from_iso(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True)
class State:
    file_name: str | None
    total: int
    published: int
    next_index: int
    active: bool
    finished: bool
    finish_notified: bool
    last_published_at: datetime | None
    next_publish_at: datetime | None
    uploaded_at: datetime | None

    @property
    def has_list(self) -> bool:
        return self.total > 0

    @property
    def remaining(self) -> int:
        return max(self.total - self.published, 0)


class Database:
    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    # ---------- жизненный цикл ----------
    async def connect(self) -> None:
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await asyncio.to_thread(self._open)
        log.info("База данных открыта: %s", self._path)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")  # прогресс не должен теряться
        conn.executescript(SCHEMA)
        conn.commit()
        return conn

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await asyncio.to_thread(conn.close)

    # ---------- чтение ----------
    async def get_state(self) -> State:
        async with self._lock:
            row = await asyncio.to_thread(self._get_state_sync)
        return State(
            file_name=row["file_name"],
            total=row["total"],
            published=row["published"],
            next_index=row["next_index"],
            active=bool(row["active"]),
            finished=bool(row["finished"]),
            finish_notified=bool(row["finish_notified"]),
            last_published_at=_from_iso(row["last_published_at"]),
            next_publish_at=_from_iso(row["next_publish_at"]),
            uploaded_at=_from_iso(row["uploaded_at"]),
        )

    def _get_state_sync(self) -> sqlite3.Row:
        return self._conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()

    async def get_question(self, idx: int) -> str | None:
        async with self._lock:
            row = await asyncio.to_thread(
                lambda: self._conn.execute(
                    "SELECT text FROM questions WHERE idx = ?", (idx,)
                ).fetchone()
            )
        return row["text"] if row else None

    # ---------- запись ----------
    async def replace_questions(self, file_name: str, questions: Sequence[str]) -> None:
        """Атомарно заменяет список: старый удаляется, прогресс сбрасывается,
        публикация выключена (ждём /on)."""
        async with self._lock:
            await asyncio.to_thread(self._replace_sync, file_name, list(questions))

    def _replace_sync(self, file_name: str, questions: list[str]) -> None:
        conn = self._conn
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM questions")
            conn.executemany(
                "INSERT INTO questions (idx, text) VALUES (?, ?)",
                list(enumerate(questions)),
            )
            conn.execute(
                """UPDATE meta SET file_name=?, total=?, published=0, next_index=0,
                   active=0, finished=0, finish_notified=1,
                   last_published_at=NULL, next_publish_at=NULL, uploaded_at=?
                   WHERE id=1""",
                (file_name, len(questions), _to_iso(_now())),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    async def set_active(self, active: bool) -> None:
        async with self._lock:
            await asyncio.to_thread(self._exec, "UPDATE meta SET active=? WHERE id=1",
                                    (int(active),))

    async def set_finish_notified(self, value: bool = True) -> None:
        async with self._lock:
            await asyncio.to_thread(self._exec,
                                    "UPDATE meta SET finish_notified=? WHERE id=1",
                                    (int(value),))

    async def mark_published(self, idx: int, next_publish_at: datetime) -> bool:
        """Атомарно фиксирует успешную публикацию вопроса idx.

        Условие `next_index = idx` защищает от двойной фиксации одного вопроса.
        Если это был последний вопрос — выставляет finished=1, active=0
        и finish_notified=0 (уведомление владельцу ещё не отправлено).
        """
        now = _to_iso(_now())
        async with self._lock:
            rowcount = await asyncio.to_thread(
                self._exec,
                """UPDATE meta SET
                       published = published + 1,
                       next_index = next_index + 1,
                       last_published_at = ?,
                       finished = CASE WHEN next_index + 1 >= total THEN 1 ELSE 0 END,
                       active = CASE WHEN next_index + 1 >= total THEN 0 ELSE active END,
                       finish_notified = CASE WHEN next_index + 1 >= total
                                              THEN 0 ELSE finish_notified END,
                       next_publish_at = CASE WHEN next_index + 1 >= total
                                              THEN NULL ELSE ? END
                   WHERE id = 1 AND next_index = ? AND finished = 0""",
                (now, _to_iso(next_publish_at), idx),
            )
        return rowcount == 1

    def _exec(self, sql: str, params: tuple = ()) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount
