from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger("crawler")

DEFAULT_USER_AGENT = "AsyncCrawler"


class ErrorKind(StrEnum):
    HTTP = "http"
    TIMEOUT = "timeout"
    NETWORK = "network"
    INVALID_URL = "invalid_url"


class FetchError(Exception):
    def __init__(self, url: str, kind: ErrorKind, message: str, status: int | None = None) -> None:
        super().__init__(f"{url}: {kind.value}: {message}")
        self.url = url
        self.kind = kind
        self.message = message
        self.status = status


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    status: int | None
    content: str | None
    error: FetchError | None
    elapsed: float

    @property
    def ok(self) -> bool:
        return self.error is None


class AsyncCrawler:
    def __init__(
        self,
        max_concurrent: int = 10,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        total_timeout: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError(f"max_concurrent должен быть целым ≥ 1, получено {max_concurrent!r}")
        for name, value in (("connect_timeout", connect_timeout), ("read_timeout", read_timeout),
                            ("total_timeout", total_timeout)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} должен быть числом > 0, получено {value!r}")

        self._max_concurrent = max_concurrent
        self._timeout = aiohttp.ClientTimeout(
            total=total_timeout,
            connect=connect_timeout,
            sock_read=read_timeout,
        )
        self._user_agent = user_agent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._session: aiohttp.ClientSession | None = None
        self._closed = False
        self._last_failures: dict[str, FetchError] = {}

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_failures(self) -> dict[str, FetchError]:
        return dict(self._last_failures)

    async def fetch_url(self, url: str) -> str:
        result = await self.fetch(url)
        if result.error is not None:
            raise result.error
        assert result.content is not None
        return result.content

    async def fetch_urls(self, urls: list[str]) -> dict[str, str]:
        results = await self.fetch_all(urls)
        return {r.url: r.content for r in results if r.ok and r.content is not None}

    async def fetch_all(self, urls: list[str]) -> list[FetchResult]:
        self._ensure_open()
        unique = self._validate_url_list(urls)
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(self.fetch(url)) for url in unique]
        results = [task.result() for task in tasks]

        self._last_failures = {r.url: r.error for r in results if r.error is not None}
        log.info("Готово: загружено %d из %d, ошибок %d",
                 len(results) - len(self._last_failures), len(results), len(self._last_failures))
        return results

    async def fetch(self, url: str) -> FetchResult:
        self._ensure_open()
        if not isinstance(url, str):
            raise TypeError(f"URL должен быть строкой, получено {type(url).__name__}")
        url = url.strip()
        invalid = self._check_url(url)
        if invalid is not None:
            log.warning("⚠️  %s — %s: %s", url, ErrorKind.INVALID_URL.value, invalid)
            return FetchResult(url, None, None, FetchError(url, ErrorKind.INVALID_URL, invalid), 0.0)

        session = self._get_session()
        async with self._semaphore:
            log.info("▶️  %s", url)
            started = time.perf_counter()
            status: int | None = None
            try:
                async with session.get(url) as response:
                    status = response.status
                    response.raise_for_status()
                    content = await response.text(errors="replace")
            except aiohttp.ClientResponseError as exc:
                error = FetchError(url, ErrorKind.HTTP, f"HTTP {exc.status} {exc.message}", exc.status)
            except TimeoutError as exc:
                error = FetchError(url, ErrorKind.TIMEOUT, _describe_timeout(exc, self._timeout), status)
            except aiohttp.ClientError as exc:
                error = FetchError(url, ErrorKind.NETWORK, f"{type(exc).__name__}: {exc}", status)
            else:
                elapsed = time.perf_counter() - started
                log.info("✅ %s — %d, %d символов за %.2f с", url, status, len(content), elapsed)
                return FetchResult(url, status, content, None, elapsed)

        elapsed = time.perf_counter() - started
        log.warning("⚠️  %s — %s: %s (%.2f с)", url, error.kind.value, error.message, elapsed)
        return FetchResult(url, status, None, error, elapsed)

    async def close(self) -> None:
        self._closed = True
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def __aenter__(self) -> AsyncCrawler:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def _get_session(self) -> aiohttp.ClientSession:
        self._ensure_open()
        if self._session is None:
            connector = aiohttp.TCPConnector(
                limit=self._max_concurrent,
                limit_per_host=self._max_concurrent,
                ttl_dns_cache=300,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=self._timeout,
                headers={"User-Agent": self._user_agent},
            )
        return self._session

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Краулер закрыт")

    @staticmethod
    def _check_url(url: str) -> str | None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return f"поддерживаются только http и https, а не {parts.scheme or 'пустая схема'!r}"
        if not parts.hostname:
            return "в URL нет хоста"
        return None

    @staticmethod
    def _validate_url_list(urls: list[str]) -> list[str]:
        if isinstance(urls, str) or not isinstance(urls, (list, tuple)):
            raise TypeError(f"urls должен быть списком строк, получено {type(urls).__name__}")
        bad = [u for u in urls if not isinstance(u, str)]
        if bad:
            raise TypeError(f"Все URL должны быть строками, а не: {bad!r}")
        return list(dict.fromkeys(u.strip() for u in urls))


def _describe_timeout(exc: TimeoutError, timeout: aiohttp.ClientTimeout) -> str:
    if isinstance(exc, aiohttp.ConnectionTimeoutError):
        return f"не удалось подключиться за {timeout.connect} с (connect)"
    if isinstance(exc, aiohttp.SocketTimeoutError):
        return f"сервер молчал дольше {timeout.sock_read} с (read)"
    return f"запрос не уложился в {timeout.total} с (total)"
