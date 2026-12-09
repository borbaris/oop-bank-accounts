from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .concurrency import SemaphoreManager
from .filters import UrlFilter
from .parser import HTMLParser, empty_page, normalize_url
from .url_queue import CrawlerQueue

log = logging.getLogger("crawler")

DEFAULT_USER_AGENT = "AsyncCrawler"

ProgressCallback = Callable[[dict[str, Any]], None]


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
    final_url: str | None = None
    content_type: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class AsyncCrawler:
    def __init__(
        self,
        max_concurrent: int = 10,
        max_depth: int = 2,
        *,
        max_per_domain: int | None = None,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        total_timeout: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
        parser: HTMLParser | None = None,
    ) -> None:
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError(f"max_concurrent должен быть целым ≥ 1, получено {max_concurrent!r}")
        for name, value in (("connect_timeout", connect_timeout), ("read_timeout", read_timeout),
                            ("total_timeout", total_timeout)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} должен быть числом > 0, получено {value!r}")
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise ValueError(f"max_depth должен быть целым ≥ 0, получено {max_depth!r}")

        self._max_concurrent = max_concurrent
        self._timeout = aiohttp.ClientTimeout(
            total=total_timeout,
            connect=connect_timeout,
            sock_read=read_timeout,
        )
        self._user_agent = user_agent
        self._max_depth = max_depth
        self._limits = SemaphoreManager(max_concurrent, max_per_domain)
        self._max_per_domain = max_per_domain
        self._session: aiohttp.ClientSession | None = None
        self._closed = False
        self._last_failures: dict[str, FetchError] = {}
        self._parser = parser or HTMLParser()
        self._crawling = False
        self._queue = CrawlerQueue()
        self._visited: set[str] = set()
        self._processed: dict[str, dict[str, Any]] = {}
        self._skipped: Counter[str] = Counter()
        self._crawl_started: float | None = None
        self._crawl_finished: float | None = None

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def max_depth(self) -> int:
        return self._max_depth

    @property
    def visited_urls(self) -> set[str]:
        return set(self._visited)

    @property
    def processed_urls(self) -> dict[str, dict[str, Any]]:
        return dict(self._processed)

    @property
    def failed_urls(self) -> dict[str, str]:
        return self._queue.failed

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
        async with self._limits.slot(url):
            log.info("▶️  %s", url)
            started = time.perf_counter()
            status: int | None = None
            try:
                async with session.get(url) as response:
                    status = response.status
                    response.raise_for_status()
                    content = await response.text(errors="replace")
                    final_url, content_type = str(response.url), response.content_type
            except aiohttp.ClientResponseError as exc:
                error = FetchError(url, ErrorKind.HTTP, f"HTTP {exc.status} {exc.message}", exc.status)
            except TimeoutError as exc:
                error = FetchError(url, ErrorKind.TIMEOUT, _describe_timeout(exc, self._timeout), status)
            except aiohttp.ClientError as exc:
                error = FetchError(url, ErrorKind.NETWORK, f"{type(exc).__name__}: {exc}", status)
            else:
                elapsed = time.perf_counter() - started
                log.info("✅ %s — %d, %d символов за %.2f с", url, status, len(content), elapsed)
                return FetchResult(url, status, content, None, elapsed, final_url, content_type)

        elapsed = time.perf_counter() - started
        log.warning("⚠️  %s — %s: %s (%.2f с)", url, error.kind.value, error.message, elapsed)
        return FetchResult(url, status, None, error, elapsed)

    async def fetch_and_parse(self, url: str) -> dict[str, Any]:
        result = await self.fetch(url)
        if result.error is not None:
            page = empty_page(result.url)
            page.update(final_url=None, status=result.status,
                        error={"kind": result.error.kind.value, "message": result.error.message})
            return page

        assert result.content is not None
        base = result.final_url or result.url
        page = await self._parser.parse_html(result.content, base)
        if result.content_type and "html" not in result.content_type:
            message = f"ответ не HTML ({result.content_type}) — разобран как есть"
            log.warning("⚠️  %s — %s", result.url, message)
            page["warnings"].insert(0, message)
        page.update(url=result.url, final_url=base, status=result.status, error=None)
        return page

    async def crawl(
        self,
        start_urls: list[str],
        max_pages: int = 100,
        *,
        same_domain_only: bool = True,
        include_patterns: Iterable[str] | None = None,
        exclude_patterns: Iterable[str] | None = None,
        on_progress: ProgressCallback | None = None,
        progress_interval: float = 1.0,
    ) -> dict[str, dict[str, Any]]:
        self._ensure_open()
        start = self._validate_url_list(start_urls)
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise ValueError(f"max_pages должен быть целым ≥ 1, получено {max_pages!r}")
        if isinstance(progress_interval, bool) or not isinstance(progress_interval, (int, float)) \
                or progress_interval <= 0:
            raise ValueError(f"progress_interval должен быть числом > 0, получено {progress_interval!r}")
        url_filter = UrlFilter(same_domain_only=same_domain_only, include_patterns=include_patterns,
                               exclude_patterns=exclude_patterns)
        if self._crawling:
            raise RuntimeError("Обход уже идёт: второй crawl() на том же краулере запускать нельзя")

        self._crawling = True
        self._queue = CrawlerQueue(max_urls=max_pages, max_per_domain=self._max_per_domain)
        self._visited, self._processed, self._skipped = set(), {}, Counter()
        self._crawl_started, self._crawl_finished = time.perf_counter(), None
        try:
            for url in start:
                if self._queue.add_url(url, depth=0):
                    url_filter.allow_host_of(url)
                else:
                    log.warning("⚠️  стартовый URL пропущен: %r (невалидный или повтор)", url)

            report = on_progress or _log_progress
            stop = asyncio.Event()
            async with asyncio.TaskGroup() as group:
                group.create_task(self._report_progress(report, stop, progress_interval))
                workers = [group.create_task(self._worker(url_filter))
                           for _ in range(self._max_concurrent)]
                await asyncio.wait(workers)
                stop.set()
        finally:
            self._crawl_finished = time.perf_counter()
            self._crawling = False
        return self.processed_urls

    def get_stats(self) -> dict[str, Any]:
        stats = self._queue.get_stats()
        if self._crawl_started is None:
            elapsed = 0.0
        else:
            elapsed = (self._crawl_finished or time.perf_counter()) - self._crawl_started
        done = stats["processed"] + stats["failed"]
        stats.update(
            elapsed=elapsed,
            pages_per_sec=done / elapsed if elapsed > 0 else 0.0,
            skipped=dict(self._skipped),
            concurrency=self._limits.get_stats(),
        )
        return stats

    async def _worker(self, url_filter: UrlFilter) -> None:
        while (url := await self._queue.get_next()) is not None:
            depth = self._queue.depth_of(url)
            self._visited.add(url)
            try:
                page = await self.fetch_and_parse(url)
            except Exception as exc:  # ошибка на одной странице не должна останавливать весь обход
                log.exception("💥 %s — непредвиденная ошибка", url)
                self._queue.mark_failed(url, f"{type(exc).__name__}: {exc}")
                continue

            if page["error"] is not None:
                self._queue.mark_failed(url, f"{page['error']['kind']}: {page['error']['message']}")
                continue

            final = normalize_url(page["final_url"] or url)
            if final is not None and final != url:
                self._visited.add(final)
                self._queue.mark_seen(final)
                if depth == 0:
                    url_filter.allow_host_of(final)  # python.org → www.python.org: это тот же сайт

            page["depth"] = depth
            self._processed[url] = page
            self._enqueue_links(page["links"], depth + 1, url_filter)
            self._queue.mark_processed(url)

    def _enqueue_links(self, links: list[str], depth: int, url_filter: UrlFilter) -> None:
        for link in links:
            if self._queue.is_known(link):
                self._skipped["duplicate"] += 1
            elif depth > self._max_depth:
                self._skipped["too_deep"] += 1
            elif (reason := url_filter.skip_reason(link)) is not None:
                self._skipped[reason.value] += 1
            else:
                self._queue.add_url(link, priority=-depth, depth=depth)

    async def _report_progress(self, report: ProgressCallback, stop: asyncio.Event, interval: float) -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                finished = False
            else:
                finished = True
            try:
                report(self.get_stats() | {"finished": finished})
            except Exception:
                log.exception("ошибка в обработчике прогресса")
            if finished:
                return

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


def format_progress(stats: dict[str, Any]) -> str:
    """Одна строка прогресса: обработано, в очереди, ошибок, скорость."""
    return (f"📄 обработано {stats['processed']:>4} | ⏳ в очереди {stats['queued']:>4} | "
            f"🔄 качается {stats['in_progress']:>2} | ❌ ошибок {stats['failed']:>3} | "
            f"⚡ {stats['pages_per_sec']:5.1f} стр/с | {stats['elapsed']:5.1f} с")


def _log_progress(stats: dict[str, Any]) -> None:
    log.info("%s", format_progress(stats))
