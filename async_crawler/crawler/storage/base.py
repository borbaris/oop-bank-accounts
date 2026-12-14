from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, ClassVar

from ..retry import RetryStrategy

log = logging.getLogger("crawler.storage")

RECORD_FIELDS = ("url", "title", "text", "links", "metadata", "crawled_at", "status_code", "content_type")


def normalize_record(data: Mapping[str, Any]) -> dict[str, Any]:
    """Привести запись к стандартному виду (поля RECORD_FIELDS). Лишние ключи отбрасываются."""
    if not isinstance(data, Mapping):
        raise TypeError(f"запись должна быть словарём, получено {type(data).__name__}")
    url = data.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"в записи нет url: {data.get('url')!r}")

    links = [] if data.get("links") is None else data["links"]
    if isinstance(links, str) or not all(isinstance(link, str) for link in links):
        raise ValueError(f"links должен быть списком строк, получено {links!r}")
    metadata = {} if data.get("metadata") is None else data["metadata"]
    if not isinstance(metadata, Mapping):
        raise ValueError(f"metadata должен быть словарём, получено {metadata!r}")
    status = data.get("status_code")
    if status is not None and (isinstance(status, bool) or not isinstance(status, int)):
        raise ValueError(f"status_code должен быть целым, получено {status!r}")

    return {
        "url": url.strip(),
        "title": _optional_str(data.get("title")),
        "text": _optional_str(data.get("text")) or "",
        "links": list(links),
        "metadata": dict(metadata),
        "crawled_at": as_datetime(data.get("crawled_at")),
        "status_code": status,
        "content_type": _optional_str(data.get("content_type")),
    }


def page_to_record(page: Mapping[str, Any]) -> dict[str, Any]:
    """Страница из fetch_and_parse() → стандартная запись для хранилища."""
    return normalize_record({
        "url": page["url"],
        "title": page.get("title"),
        "text": page.get("text"),
        "links": page.get("links"),
        "metadata": page.get("metadata"),
        "crawled_at": page.get("crawled_at"),
        "status_code": page.get("status"),
        "content_type": page.get("content_type"),
    })


def as_datetime(value: Any) -> datetime:
    """datetime, ISO-строка или None (= сейчас) → datetime с часовым поясом (UTC, если пояс не указан)."""
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError(f"crawled_at должен быть datetime или ISO-строкой, получено {value!r}")
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def json_default(value: Any) -> Any:
    """Для json.dumps: datetime → ISO-строка."""
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} не сериализуется в JSON")


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"ожидалась строка, получено {value!r}")
    return value


class DataStorage(ABC):
    """Куда краулер складывает страницы. Использование: async with Storage(...) as s: await s.save(...)"""

    @abstractmethod
    async def save(self, data: Mapping[str, Any]) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    async def flush(self) -> None:
        """Записать всё, что накоплено в буфере."""

    def get_stats(self) -> dict[str, Any]:
        return {}

    async def save_many(self, items: Iterable[Mapping[str, Any]]) -> None:
        for item in items:
            await self.save(item)

    async def __aenter__(self) -> DataStorage:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.close()


class BufferedStorage(DataStorage):
    """Копит записи в буфере и пишет пачками (batch_size штук или раз в flush_interval секунд).

    Ошибки записи повторяются (retry); если не помогло — пачка уходит в failed_records,
    ошибка логируется, а save() и close() не падают: краулер продолжает работу.
    """

    retryable_errors: ClassVar[tuple[type[BaseException], ...]] = (OSError,)

    def __init__(self, *, batch_size: int = 50, flush_interval: float = 5.0,
                 retry: RetryStrategy | None = None) -> None:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError(f"batch_size должен быть целым ≥ 1, получено {batch_size!r}")
        if isinstance(flush_interval, bool) or not isinstance(flush_interval, (int, float)) or flush_interval <= 0:
            raise ValueError(f"flush_interval должен быть числом > 0, получено {flush_interval!r}")
        self.batch_size = batch_size
        self.flush_interval = float(flush_interval)
        self._retry = retry or RetryStrategy(max_retries=3, base_delay=0.1, timeout_factor=1,
                                             retry_on=self.retryable_errors)
        self._buffer: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._last_flush = time.monotonic()
        self._closed = False
        self._failed: list[dict[str, Any]] = []
        self._saved = 0
        self._batches = 0
        self._write_time = 0.0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def failed_records(self) -> list[dict[str, Any]]:
        """Записи, которые так и не удалось сохранить (после всех повторов)."""
        return list(self._failed)

    async def save(self, data: Mapping[str, Any]) -> None:
        if self._closed:
            raise RuntimeError(f"{type(self).__name__} закрыт")
        self._buffer.append(normalize_record(data))
        if len(self._buffer) >= self.batch_size or time.monotonic() - self._last_flush >= self.flush_interval:
            await self.flush()

    async def flush(self) -> None:
        async with self._lock:  # пока одна пачка пишется, другие ждут: строки в файле не перемешаются
            self._last_flush = time.monotonic()
            if not self._buffer:
                return
            batch, self._buffer = self._buffer, []
            started = time.perf_counter()
            try:
                await self._retry.execute_with_retry(self._write_batch, batch)
            except asyncio.CancelledError:
                self._buffer[:0] = batch  # отменили посреди записи — пачка вернётся в буфер, не потеряется
                raise
            except Exception as exc:
                self._failed.extend(batch)
                log.error("💾 %s — не удалось сохранить %d записей: %s: %s",
                          self.describe(), len(batch), type(exc).__name__, exc)
                return
            finally:
                self._write_time += time.perf_counter() - started
            self._saved += len(batch)
            self._batches += 1
            log.debug("💾 %s — записано %d (всего %d)", self.describe(), len(batch), self._saved)

    async def close(self) -> None:
        if self._closed:
            return
        try:
            await self.flush()
        finally:
            self._closed = True
            try:
                await self._close()
            except Exception as exc:
                log.error("💾 %s — ошибка при закрытии: %s: %s", self.describe(), type(exc).__name__, exc)

    def get_stats(self) -> dict[str, Any]:
        retry = self._retry.get_stats()
        return {
            "storage": self.describe(),
            "saved": self._saved,
            "pending": len(self._buffer),
            "failed": len(self._failed),
            "batches": self._batches,
            "write_retries": retry["retries"],
            "write_time": self._write_time,
            "avg_batch_time": self._write_time / self._batches if self._batches else 0.0,
        }

    def describe(self) -> str:
        return type(self).__name__

    @abstractmethod
    async def _write_batch(self, records: list[dict[str, Any]]) -> None:
        """Записать пачку целиком или выбросить исключение, ничего не оставив (повтор будет с нуля)."""

    @abstractmethod
    async def _close(self) -> None: ...


class MultiStorage(DataStorage):
    """Сохраняет каждую запись сразу в несколько хранилищ. Сбой одного не мешает остальным."""

    def __init__(self, *storages: DataStorage) -> None:
        if not storages or not all(isinstance(s, DataStorage) for s in storages):
            raise TypeError("MultiStorage(*storages) — нужен хотя бы один DataStorage")
        self.storages = storages

    async def save(self, data: Mapping[str, Any]) -> None:
        record = normalize_record(data)
        await self._each("save", record)

    async def flush(self) -> None:
        await self._each("flush")

    async def close(self) -> None:
        await self._each("close")

    def get_stats(self) -> dict[str, Any]:
        return {"storages": [s.get_stats() for s in self.storages]}

    async def _each(self, method: str, *args: Any) -> None:
        results = await asyncio.gather(*(getattr(s, method)(*args) for s in self.storages), return_exceptions=True)
        for storage, result in zip(self.storages, results):
            if isinstance(result, Exception):
                log.error("💾 %s.%s — %s: %s", type(storage).__name__, method, type(result).__name__, result)
