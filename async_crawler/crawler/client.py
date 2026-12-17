from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import Counter
from contextvars import ContextVar
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .circuit_breaker import CircuitBreaker
from .concurrency import SemaphoreManager, domain_of
from .errors import (CircuitOpenError, ErrorKind, FetchError, NetworkError, ParseError, TransientError,
                     make_error)
from .filters import UrlFilter
from .parser import HTMLParser, empty_page, normalize_url
from .rate_limit import RateLimiter
from .retry import RetryStrategy, current_retry
from .robots import RobotsParser, product_token
from .stats import CrawlerStats
from .storage import DataStorage, page_to_record
from .url_queue import CrawlerQueue

log = logging.getLogger("crawler")

DEFAULT_USER_AGENT = "AsyncCrawler"

ProgressCallback = Callable[[dict[str, Any]], None]

# Для запроса robots.txt ответ 404 — норма (файла нет — ограничений нет), а не повод для WARNING.
_missing_is_normal: ContextVar[bool] = ContextVar("missing_is_normal", default=False)


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    status: int | None
    content: str | None
    error: FetchError | None
    elapsed: float
    final_url: str | None = None
    content_type: str | None = None
    attempts: int = 1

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
        user_agent: str | Sequence[str] = DEFAULT_USER_AGENT,
        parser: HTMLParser | None = None,
        requests_per_second: float | None = None,
        per_domain_rate: bool = True,
        min_delay: float = 0.0,
        jitter: float = 0.0,
        respect_robots: bool = False,
        retry_strategy: RetryStrategy | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        storage: DataStorage | None = None,
        stats: CrawlerStats | None = None,
        proxy: str | None = None,
        cookies: Mapping[str, str] | None = None,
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
        self._user_agents = _validate_user_agents(user_agent)
        self._next_agent = itertools.cycle(self._user_agents).__next__
        self._rate = RateLimiter(requests_per_second, per_domain_rate, min_delay=min_delay, jitter=jitter)
        self._retry = retry_strategy or RetryStrategy(max_retries=0)
        self._breaker = circuit_breaker
        self._errors: list[dict[str, Any]] = []
        self._storage = storage
        self._storage_errors = 0
        self._stats = stats or CrawlerStats()
        self._proxy = proxy
        self._cookies = dict(cookies or {})
        self._respect_robots = bool(respect_robots)
        self._robots = RobotsParser(self._download_robots)
        self._robots_blocked = 0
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
    def stats(self) -> CrawlerStats:
        return self._stats

    @property
    def blocked_urls(self) -> dict[str, str]:
        return self._queue.blocked

    @property
    def user_agent(self) -> str:
        return self._user_agents[0]

    @property
    def robots(self) -> RobotsParser:
        return self._robots

    @property
    def retry_strategy(self) -> RetryStrategy:
        return self._retry

    @property
    def circuit_breaker(self) -> CircuitBreaker | None:
        return self._breaker

    @property
    def errors(self) -> list[dict[str, Any]]:
        """Итоговые ошибки запросов (после всех повторов), по одной на запрос."""
        return [dict(e) for e in self._errors]

    def error_report(self) -> dict[str, Any]:
        retry = self._retry.get_stats()
        return {
            "errors_by_type": retry["errors_by_type"],
            "attempts": retry["attempts"],
            "retries": retry["retries"],
            "recovered_by_retry": retry["recovered"],
            "avg_retry_time": retry["avg_retry_time"],
            "permanent_errors": retry["permanent_errors"],
            "gave_up": retry["gave_up"],
            "circuit_breaker": self._breaker.get_stats() if self._breaker else {},
            "final_errors": self.errors,
        }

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
            error = make_error(url, ErrorKind.INVALID_URL, invalid)
            self._remember_error(error)
            return FetchResult(url, None, None, error, 0.0)

        user_agent = self._next_agent()
        if self._respect_robots:
            blocked = await self._check_robots(url, user_agent)
            if blocked is not None:
                return blocked
        return await self._fetch_with_retries(url, user_agent)

    async def _check_robots(self, url: str, user_agent: str) -> FetchResult | None:
        rules = await self._robots.load(url)
        self._rate.set_domain_delay(domain_of(url), rules.crawl_delay(user_agent))
        if rules.can_fetch(url, user_agent):
            return None
        self._robots_blocked += 1
        message = f"запрещено robots.txt для {product_token(user_agent)!r}"
        log.warning("🚫 %s — %s", url, message)
        return FetchResult(url, None, None, make_error(url, ErrorKind.ROBOTS, message), 0.0)

    async def _fetch_with_retries(self, url: str, user_agent: str) -> FetchResult:
        started = time.perf_counter()
        try:
            result = await self._retry.execute_with_retry(self._attempt, url, user_agent)
            return replace(result, elapsed=time.perf_counter() - started)  # время всех попыток с паузами
        except FetchError as error:
            self._remember_error(error)
            return FetchResult(url, error.status, None, error, time.perf_counter() - started, attempts=error.attempt)

    async def _attempt(self, url: str, user_agent: str) -> FetchResult:
        """Одна попытка: проверить circuit breaker, сделать запрос, отчитаться о здоровье домена.
        Ошибку выбрасывает, чтобы RetryStrategy решила, повторять ли."""
        domain = domain_of(url)
        if self._breaker is not None and not self._breaker.allow(domain):
            wait = self._breaker.retry_in(domain)
            raise CircuitOpenError(url, ErrorKind.CIRCUIT_OPEN, f"домен {domain} временно отключён, ещё {wait:.1f} с",
                                   retry_after=wait, attempt=current_retry().attempt)

        result = await self._fetch_once(url, user_agent)
        error = result.error
        if self._breaker is not None:
            if isinstance(error, (TransientError, NetworkError)):
                self._breaker.record_failure(domain)
            else:
                self._breaker.record_success(domain)
        if error is None:
            self._rate.report_success(domain)
            return result
        if error.retry_after is not None:
            self._rate.report_failure(domain, error.retry_after)  # Retry-After касается всех запросов к домену
        raise error

    async def _fetch_once(self, url: str, user_agent: str) -> FetchResult:
        session = self._get_session()
        retry = current_retry()
        timeout = _scaled(self._timeout, retry.timeout_scale)
        async with self._limits.slot(url):
            await self._rate.acquire(domain_of(url))
            log.info("▶️  %s", url)
            started = time.perf_counter()
            status: int | None = None
            try:
                async with session.get(url, headers={"User-Agent": user_agent}, timeout=timeout,
                                       proxy=self._proxy) as response:
                    status = response.status
                    response.raise_for_status()
                    content = await response.text(errors="replace")
                    final_url, content_type = str(response.url), response.content_type
            except aiohttp.ClientResponseError as exc:
                error = make_error(url, ErrorKind.HTTP, f"HTTP {exc.status} {exc.message}", exc.status,
                                   _retry_after(exc.headers), retry.attempt)
            except TimeoutError as exc:
                error = make_error(url, ErrorKind.TIMEOUT, _describe_timeout(exc, timeout), status,
                                   attempt=retry.attempt)
            except aiohttp.ClientError as exc:
                error = make_error(url, ErrorKind.NETWORK, f"{type(exc).__name__}: {exc}", status,
                                   attempt=retry.attempt)
            else:
                elapsed = time.perf_counter() - started
                log.info("✅ %s — %d, %d символов за %.2f с", url, status, len(content), elapsed)
                return FetchResult(url, status, content, None, elapsed, final_url, content_type, retry.attempt)

        elapsed = time.perf_counter() - started
        level = logging.INFO if _missing_is_normal.get() and status in (404, 410) else logging.WARNING
        log.log(level, "⚠️  %s — %s: %s (%.2f с) [%s, попытка %d]", url, error.kind.value, error.message, elapsed,
                type(error).__name__, retry.attempt)
        return FetchResult(url, status, None, error, elapsed, attempts=retry.attempt)

    async def fetch_and_parse(self, url: str) -> dict[str, Any]:
        result = await self.fetch(url)
        if result.error is not None:
            page = empty_page(result.url)
            page.update(final_url=None, status=result.status, error=result.error.to_dict(), elapsed=result.elapsed)
            return page

        assert result.content is not None
        base = result.final_url or result.url
        try:
            page = await self._parser.parse_html(result.content, base)
        except Exception as exc:
            error = ParseError(result.url, ErrorKind.PARSE, f"{type(exc).__name__}: {exc}", result.status,
                               attempt=result.attempts)
            log.error("📄 %s — ParseError: %s", result.url, error.message)
            self._remember_error(error)
            page = empty_page(result.url)
            page.update(final_url=base, status=result.status, error=error.to_dict(), elapsed=result.elapsed)
            return page
        if result.content_type and "html" not in result.content_type:
            message = f"ответ не HTML ({result.content_type}) — разобран как есть"
            log.warning("⚠️  %s — %s", result.url, message)
            page["warnings"].insert(0, message)
        page.update(url=result.url, final_url=base, status=result.status, error=None,
                    content_type=result.content_type, crawled_at=datetime.now(UTC).isoformat(),
                    elapsed=result.elapsed)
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
        self._stats.start()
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
            self._stats.stop()
            await self._flush_storage()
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
            rate=self._rate.get_stats(),
            retry=self._retry.get_stats(),
            circuit=self._breaker.get_stats() if self._breaker else {},
            storage=(self._storage.get_stats() if self._storage else {}) | {"crawler_errors": self._storage_errors},
            robots_blocked_total=self._robots_blocked,
            summary=self._stats.summary(),
        )
        return stats

    async def _worker(self, url_filter: UrlFilter) -> None:
        while (url := await self._queue.get_next()) is not None:
            depth = self._queue.depth_of(url)
            self._visited.add(url)
            try:
                page = await self.fetch_and_parse(url)
            except Exception as exc:
                log.exception("💥 %s — непредвиденная ошибка", url)
                self._queue.mark_failed(url, f"{type(exc).__name__}: {exc}")
                self._stats.record_failure(url, None, type(exc).__name__)
                continue

            error = page["error"]
            if error is not None and error["kind"] == ErrorKind.ROBOTS:
                self._queue.mark_blocked(url, error["message"])
                self._stats.record_blocked(url)
                continue
            if error is not None:
                self._queue.mark_failed(url, f"{error['type']}: {error['message']}")
                self._stats.record_failure(url, page["status"], error["type"], elapsed=page.get("elapsed", 0.0))
                continue
            self._stats.record_success(url, page["status"], elapsed=page.get("elapsed", 0.0), depth=depth,
                                       content_type=page.get("content_type"))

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
            await self._store(page)

    async def _store(self, page: dict[str, Any]) -> None:
        """Сохранить страницу. Любая ошибка сохранения логируется, но обход продолжается."""
        if self._storage is None:
            return
        try:
            await self._storage.save(page_to_record(page))
        except Exception:
            self._storage_errors += 1
            log.exception("💾 %s — не удалось сохранить страницу", page.get("url"))

    async def _flush_storage(self) -> None:
        if self._storage is None:
            return
        try:
            await self._storage.flush()
        except Exception:
            self._storage_errors += 1
            log.exception("💾 не удалось сбросить буфер хранилища")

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

    def _remember_error(self, error: FetchError) -> None:
        self._errors.append({"url": error.url, **error.to_dict()})

    async def _download_robots(self, robots_url: str) -> tuple[int | None, str | None]:
        token = _missing_is_normal.set(True)
        try:
            result = await self._fetch_with_retries(robots_url, self.user_agent)
        finally:
            _missing_is_normal.reset(token)
        return result.status, result.content

    @property
    def storage(self) -> DataStorage | None:
        return self._storage

    async def close(self) -> None:
        self._closed = True
        try:
            if self._storage is not None:
                try:
                    await self._storage.close()
                except Exception:
                    log.exception("💾 ошибка при закрытии хранилища")
        finally:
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
                cookies=self._cookies,
                timeout=self._timeout,
                headers={"User-Agent": self.user_agent},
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


def _validate_user_agents(user_agent: str | Sequence[str]) -> list[str]:
    agents = [user_agent] if isinstance(user_agent, str) else list(user_agent)
    if not agents or not all(isinstance(a, str) and a.strip() for a in agents):
        raise ValueError(f"user_agent — непустая строка или список непустых строк, получено {user_agent!r}")
    return [a.strip() for a in agents]


def _scaled(timeout: aiohttp.ClientTimeout, factor: float) -> aiohttp.ClientTimeout:
    if factor == 1:
        return timeout
    return aiohttp.ClientTimeout(
        total=timeout.total * factor if timeout.total else None,
        connect=timeout.connect * factor if timeout.connect else None,
        sock_read=timeout.sock_read * factor if timeout.sock_read else None,
    )


def _retry_after(headers: Mapping[str, str] | None) -> float | None:
    value = (headers or {}).get("Retry-After", "")
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None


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
            f"🚫 robots {stats['blocked']:>3} | 🔁 повторов {stats['retry']['retries']:>3} | ⚡ {stats['pages_per_sec']:5.1f} стр/с, "
            f"{stats['rate']['current_rps']:4.1f} req/s | {stats['elapsed']:5.1f} с")


def _log_progress(stats: dict[str, Any]) -> None:
    log.info("%s", format_progress(stats))
