from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite

from .base import BufferedStorage, as_datetime, json_default

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY,
    url          TEXT    NOT NULL UNIQUE,
    title        TEXT,
    text         TEXT    NOT NULL DEFAULT '',
    links        TEXT    NOT NULL DEFAULT '[]',   -- JSON-список, чтобы вернуть запись как была
    metadata     TEXT    NOT NULL DEFAULT '{}',   -- JSON-объект
    crawled_at   TEXT    NOT NULL,                -- ISO 8601 в UTC: строки сортируются как даты
    status_code  INTEGER,
    content_type TEXT
);
CREATE INDEX IF NOT EXISTS idx_pages_crawled_at ON pages (crawled_at);
CREATE INDEX IF NOT EXISTS idx_pages_status     ON pages (status_code);

-- Ссылки отдельной таблицей: «кто ссылается на страницу X» ищется по индексу, а не перебором JSON.
CREATE TABLE IF NOT EXISTS links (
    page_url TEXT NOT NULL REFERENCES pages (url) ON DELETE CASCADE,
    link     TEXT NOT NULL,
    PRIMARY KEY (page_url, link)
);
CREATE INDEX IF NOT EXISTS idx_links_link ON links (link);
"""

UPSERT_PAGE = """
INSERT INTO pages (url, title, text, links, metadata, crawled_at, status_code, content_type)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (url) DO UPDATE SET
    title = excluded.title, text = excluded.text, links = excluded.links, metadata = excluded.metadata,
    crawled_at = excluded.crawled_at, status_code = excluded.status_code, content_type = excluded.content_type
"""

COLUMNS = "url, title, text, links, metadata, crawled_at, status_code, content_type"


class SQLiteStorage(BufferedStorage):
    """SQLite через aiosqlite. Пачка записей — одна транзакция: либо вся, либо ничего.
    Повторный обход той же страницы обновляет запись, а не создаёт дубль."""

    retryable_errors = (sqlite3.OperationalError,)  # «database is locked», ошибки диска

    def __init__(self, path: str | Path, *, batch_size: int = 100, flush_interval: float = 5.0,
                 **kwargs: Any) -> None:
        super().__init__(batch_size=batch_size, flush_interval=flush_interval, **kwargs)
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None

    def describe(self) -> str:
        return f"SQLiteStorage({self.path.name})"

    async def init_db(self) -> None:
        """Открыть базу и создать таблицы и индексы (если их ещё нет)."""
        if self._db is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.path, isolation_level=None)  # транзакциями управляем сами
        try:
            await db.execute("PRAGMA journal_mode = WAL")    # читатели не мешают писателю
            await db.execute("PRAGMA synchronous = NORMAL")  # в WAL это надёжно и заметно быстрее
            await db.execute("PRAGMA foreign_keys = ON")
            await db.executescript(SCHEMA)
        except BaseException:
            await db.close()
            raise
        db.row_factory = aiosqlite.Row
        self._db = db

    async def _write_batch(self, records: list[dict[str, Any]]) -> None:
        await self.init_db()
        assert self._db is not None
        records = list({r["url"]: r for r in records}.values())  # один URL дважды в пачке — берём последний
        pages = [_to_row(r) for r in records]
        links = [(r["url"], link) for r in records for link in dict.fromkeys(r["links"])]
        await self._db.execute("BEGIN")
        try:
            await self._db.executemany(UPSERT_PAGE, pages)
            await self._db.executemany("DELETE FROM links WHERE page_url = ?", [(r["url"],) for r in records])
            await self._db.executemany("INSERT INTO links (page_url, link) VALUES (?, ?)", links)
            await self._db.execute("COMMIT")
        except BaseException:
            await self._db.execute("ROLLBACK")
            raise

    async def _close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def query(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        """Произвольный SELECT; строки — словари."""
        await self.init_db()
        assert self._db is not None
        async with self._db.execute(sql, params) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def count(self) -> int:
        return (await self.query("SELECT COUNT(*) AS n FROM pages"))[0]["n"]

    async def get(self, url: str) -> dict[str, Any] | None:
        rows = await self.query(f"SELECT {COLUMNS} FROM pages WHERE url = ?", (url,))
        return _from_row(rows[0]) if rows else None

    async def find(self, *, title_contains: str | None = None, status_code: int | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        conditions, params = [], []
        if title_contains is not None:
            conditions.append("title LIKE ? ESCAPE '\\'")
            params.append("%" + title_contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if status_code is not None:
            conditions.append("status_code = ?")
            params.append(status_code)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = await self.query(f"SELECT {COLUMNS} FROM pages {where} ORDER BY crawled_at LIMIT ?",
                                (*params, limit))
        return [_from_row(row) for row in rows]

    async def pages_linking_to(self, url: str) -> list[str]:
        rows = await self.query("SELECT page_url FROM links WHERE link = ? ORDER BY page_url", (url,))
        return [row["page_url"] for row in rows]

    async def status_summary(self) -> dict[int | None, int]:
        rows = await self.query("SELECT status_code, COUNT(*) AS n FROM pages GROUP BY status_code ORDER BY n DESC")
        return {row["status_code"]: row["n"] for row in rows}

    async def iter_pages(self, chunk: int = 200) -> AsyncIterator[dict[str, Any]]:
        """Все страницы по порядку, порциями — не загружая базу в память целиком."""
        last_id = 0
        while True:
            rows = await self.query(f"SELECT id, {COLUMNS} FROM pages WHERE id > ? ORDER BY id LIMIT ?",
                                    (last_id, chunk))
            if not rows:
                return
            for row in rows:
                last_id = row.pop("id")
                yield _from_row(row)

    def get_stats(self) -> dict[str, Any]:
        stats = super().get_stats()
        stats["file_size"] = self.path.stat().st_size if self.path.is_file() else 0
        return stats


def _to_row(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record["url"], record["title"], record["text"],
        json.dumps(record["links"], ensure_ascii=False),
        json.dumps(record["metadata"], ensure_ascii=False, default=json_default),
        record["crawled_at"].isoformat(), record["status_code"], record["content_type"],
    )


def _from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "links": json.loads(row["links"]),
        "metadata": json.loads(row["metadata"]),
        "crawled_at": as_datetime(row["crawled_at"]),
    }
