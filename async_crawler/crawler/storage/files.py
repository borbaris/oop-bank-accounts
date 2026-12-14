from __future__ import annotations

import asyncio
import codecs
import csv
import io
import json
import textwrap
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import aiofiles

from .base import RECORD_FIELDS, BufferedStorage, as_datetime, json_default, log


class FileStorage(BufferedStorage):
    """Общее для файловых форматов: ленивое открытие, запись пачки одним куском и откат при сбое."""

    def __init__(self, path: str | Path, *, encoding: str = "utf-8", append: bool = False,
                 batch_size: int = 50, flush_interval: float = 5.0, **kwargs: Any) -> None:
        super().__init__(batch_size=batch_size, flush_interval=flush_interval, **kwargs)
        codecs.lookup(encoding)  # LookupError сразу, а не при первой записи
        self.path = Path(path)
        self.encoding = encoding
        self.append = append
        self._file: Any = None

    def describe(self) -> str:
        return f"{type(self).__name__}({self.path.name})"

    def get_stats(self) -> dict[str, Any]:
        stats = super().get_stats()
        stats["file_size"] = self.path.stat().st_size if self.path.is_file() else 0
        return stats

    async def _ensure_open(self) -> None:
        if self._file is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.append and self.path.is_file() and self.path.stat().st_size > 0
        await self._before_open(existing)
        self._file = await aiofiles.open(self.path, "a" if self.append else "w", encoding=self.encoding,
                                         errors="replace", newline="")
        await self._after_open(existing)

    async def _write_batch(self, records: list[dict[str, Any]]) -> None:
        await self._ensure_open()
        text = self._render(records)
        position = await self._file.tell()
        try:
            await self._write_text(text)
        except BaseException:
            await self._rollback(position)  # обрезаем недописанный хвост, чтобы повтор не оставил мусор
            raise
        self._written(records)

    async def _write_text(self, text: str) -> None:
        await self._file.write(text)
        await self._file.flush()

    async def _rollback(self, position: int) -> None:
        try:
            await self._file.seek(position)
            await self._file.truncate()
            await self._file.flush()
        except Exception as exc:
            log.error("💾 %s — не удалось откатить частичную запись: %s", self.describe(), exc)

    async def _close(self) -> None:
        await self._ensure_open()  # даже без записей файл должен существовать (а JSON-массив — быть "[]")
        try:
            await self._before_close()
        finally:
            await self._file.close()

    async def _before_open(self, existing: bool) -> None: ...
    async def _after_open(self, existing: bool) -> None: ...
    async def _before_close(self) -> None: ...
    def _written(self, records: list[dict[str, Any]]) -> None: ...

    def _render(self, records: list[dict[str, Any]]) -> str:
        raise NotImplementedError


class JSONStorage(FileStorage):
    """JSON Lines (lines=True, по умолчанию): одна запись — одна строка. Пишется и читается построчно,
    подходит для больших объёмов, можно дописывать (append=True).
    lines=False — один красивый JSON-массив с отступами (indent); дописывать в него нельзя."""

    def __init__(self, path: str | Path, *, lines: bool = True, indent: int | None = 2, **kwargs: Any) -> None:
        if not lines and kwargs.get("append"):
            raise ValueError("дописывать (append=True) можно только в JSON Lines (lines=True)")
        super().__init__(path, encoding="utf-8", **kwargs)
        self.lines = lines
        self.indent = indent
        self._items = 0

    async def _after_open(self, existing: bool) -> None:
        if not self.lines:
            await self._write_text("[")

    def _render(self, records: list[dict[str, Any]]) -> str:
        if self.lines:
            return "".join(json.dumps(r, ensure_ascii=False, default=json_default) + "\n" for r in records)
        parts = []
        for i, record in enumerate(records):
            body = json.dumps(record, ensure_ascii=False, default=json_default, indent=self.indent)
            parts.append(("\n" if self._items + i == 0 else ",\n") + textwrap.indent(body, "  "))
        return "".join(parts)

    def _written(self, records: list[dict[str, Any]]) -> None:
        self._items += len(records)

    async def _before_close(self) -> None:
        if not self.lines:
            await self._write_text("\n]\n")

    @staticmethod
    async def read(path: str | Path) -> AsyncIterator[dict[str, Any]]:
        """Записи из файла по одной. JSON Lines читается построчно, массив — целиком."""
        async with aiofiles.open(path, encoding="utf-8") as f:
            first = await f.read(1)
            while first.isspace():
                first = await f.read(1)
            if first == "[":
                data = json.loads("[" + await f.read())
                for item in data:
                    yield _restore(item)
                return
            await f.seek(0)
            async for line in f:
                if line.strip():
                    yield _restore(json.loads(line))


class CSVStorage(FileStorage):
    """CSV: заголовки берутся из первой записи (или из существующего файла при append=True).
    Списки и словари пишутся в ячейку как JSON. Кавычки, запятые и переводы строк экранирует модуль csv.
    Символы, которых нет в кодировке (например, эмодзи в cp1251), заменяются на «?» с предупреждением."""

    def __init__(self, path: str | Path, *, encoding: str = "utf-8", delimiter: str = ",",
                 fields: Sequence[str] | None = None, **kwargs: Any) -> None:
        super().__init__(path, encoding=encoding, **kwargs)
        self.delimiter = delimiter
        self.fields: list[str] | None = list(fields) if fields else None
        self._header_written = False
        self.replaced_rows = 0

    async def _before_open(self, existing: bool) -> None:
        if existing:
            header = await asyncio.to_thread(_read_header, self.path, self.encoding, self.delimiter)
            self.fields = self.fields or header
            self._header_written = True

    def _render(self, records: list[dict[str, Any]]) -> str:
        if self.fields is None:
            self.fields = list(records[0])  # автоматическое определение заголовков
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=self.delimiter)
        if not self._header_written:
            writer.writerow(self.fields)
        for record in records:
            row = [_cell(record.get(field)) for field in self.fields]
            line_start = buffer.tell()
            writer.writerow(row)
            self._check_encoding(buffer.getvalue()[line_start:], record["url"])
        return buffer.getvalue()

    def _written(self, records: list[dict[str, Any]]) -> None:
        self._header_written = True

    def _check_encoding(self, line: str, url: str) -> None:
        try:
            line.encode(self.encoding)
        except UnicodeEncodeError as exc:
            self.replaced_rows += 1
            log.warning("💾 %s — в %s есть символы вне %s (%r), они заменены на «?»",
                        self.describe(), url, self.encoding, exc.object[exc.start:exc.end])

    def get_stats(self) -> dict[str, Any]:
        return super().get_stats() | {"replaced_rows": self.replaced_rows}

    @staticmethod
    async def read(path: str | Path, *, encoding: str = "utf-8", delimiter: str = ",") -> list[dict[str, Any]]:
        """Все записи файла; JSON-ячейки и типы восстанавливаются."""
        return await asyncio.to_thread(_read_csv, Path(path), encoding, delimiter)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, default=json_default)
    return json_default(value) if not isinstance(value, (str, int, float)) else str(value)


def _read_header(path: Path, encoding: str, delimiter: str) -> list[str]:
    with path.open(encoding=encoding, newline="") as f:
        return next(csv.reader(f, delimiter=delimiter), [])


def _read_csv(path: Path, encoding: str, delimiter: str) -> list[dict[str, Any]]:
    with path.open(encoding=encoding, newline="") as f:
        return [_restore(_parse_row(row)) for row in csv.DictReader(f, delimiter=delimiter)]


def _parse_row(row: dict[str, str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in row.items():
        if key in ("links", "metadata") and value:
            result[key] = json.loads(value)
        elif key == "status_code":
            result[key] = int(value) if value else None
        else:
            result[key] = value if value != "" or key == "text" else None
    return result


def _restore(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("crawled_at"):
        record["crawled_at"] = as_datetime(record["crawled_at"])
    return record


__all__ = ["RECORD_FIELDS", "CSVStorage", "FileStorage", "JSONStorage"]
