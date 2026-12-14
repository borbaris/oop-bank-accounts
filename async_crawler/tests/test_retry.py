"""Тесты дня 5: классификация ошибок, RetryStrategy, circuit breaker, повторы в краулере."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import unittest
from unittest import mock

from aiohttp import web

from crawler import (AsyncCrawler, CircuitBreaker, CircuitOpenError, CircuitState, ErrorKind, FetchError,
                     NetworkError, ParseError, PermanentError, RequestTimeoutError, RetryPolicy, RetryStrategy,
                     ServerError, TooManyRequestsError, TransientError, current_retry)
from crawler.errors import error_class, make_error

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

EPS = 0.01
URL = "https://s.ru/page"


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:])]


class Flaky:
    """Асинхронная функция: сначала бросает ошибки из списка, потом возвращает 'ok'."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.calls: list[float] = []
        self.contexts = []

    async def __call__(self, url: str = URL) -> str:
        self.calls.append(time.monotonic())
        self.contexts.append(current_retry())
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def http(status: int, retry_after: float | None = None) -> FetchError:
    return make_error(URL, ErrorKind.HTTP, f"HTTP {status}", status, retry_after)


def timeout() -> FetchError:
    return make_error(URL, ErrorKind.TIMEOUT, "сервер молчал")


def network() -> FetchError:
    return make_error(URL, ErrorKind.NETWORK, "ClientConnectorError: connection refused")


# ─────────────────────────── классификация ───────────────────────────

class TestClassification(unittest.TestCase):
    def test_http_statuses(self) -> None:
        expected = {
            429: TooManyRequestsError, 503: TransientError, 408: TransientError,
            500: ServerError, 502: ServerError, 504: ServerError,
            404: PermanentError, 403: PermanentError, 401: PermanentError, 410: PermanentError, 400: PermanentError,
        }
        for status, cls in expected.items():
            with self.subTest(status=status):
                self.assertIs(error_class(ErrorKind.HTTP, status), cls)

    def test_hierarchy(self) -> None:
        for cls in (RequestTimeoutError, TooManyRequestsError, ServerError, CircuitOpenError):
            self.assertTrue(issubclass(cls, TransientError))
        for cls in (TransientError, NetworkError, PermanentError, ParseError):
            self.assertTrue(issubclass(cls, FetchError), "старый код с except FetchError продолжает работать")

    def test_other_kinds(self) -> None:
        self.assertIs(error_class(ErrorKind.TIMEOUT), RequestTimeoutError)
        self.assertIs(error_class(ErrorKind.NETWORK), NetworkError)
        self.assertIs(error_class(ErrorKind.PARSE), ParseError)
        self.assertIs(error_class(ErrorKind.INVALID_URL), PermanentError)
        self.assertIs(error_class(ErrorKind.ROBOTS), PermanentError)

    def test_error_to_dict(self) -> None:
        error = make_error(URL, ErrorKind.HTTP, "HTTP 404 Not Found", 404, attempt=2)
        self.assertEqual(error.to_dict(), {"type": "PermanentError", "kind": "http", "status": 404,
                                           "message": "HTTP 404 Not Found", "attempts": 2})


# ─────────────────────────── RetryStrategy ───────────────────────────

class TestRetryStrategy(unittest.IsolatedAsyncioTestCase):
    def strategy(self, max_retries: int = 3, **kwargs) -> RetryStrategy:
        kwargs.setdefault("base_delay", 0.01)
        return RetryStrategy(max_retries, **kwargs)

    async def test_retries_timeout_then_succeeds(self) -> None:
        func = Flaky(timeout(), timeout())
        self.assertEqual(await self.strategy().execute_with_retry(func, URL), "ok")
        self.assertEqual(len(func.calls), 3)

    async def test_retries_503_and_network_errors(self) -> None:
        func = Flaky(http(503), network(), http(503))
        self.assertEqual(await self.strategy().execute_with_retry(func), "ok")
        self.assertEqual(len(func.calls), 4)

    async def test_permanent_errors_not_retried(self) -> None:
        for status in (404, 403, 401):
            with self.subTest(status=status):
                func = Flaky(http(status))
                with self.assertRaises(PermanentError):
                    await self.strategy().execute_with_retry(func)
                self.assertEqual(len(func.calls), 1)

    async def test_parse_and_foreign_errors_not_retried(self) -> None:
        for error in (ParseError(URL, ErrorKind.PARSE, "битый ответ"), ValueError("баг")):
            with self.subTest(error=type(error).__name__):
                func = Flaky(error)
                with self.assertRaises(type(error)):
                    await self.strategy().execute_with_retry(func)
                self.assertEqual(len(func.calls), 1)

    async def test_gives_up_after_max_retries(self) -> None:
        func = Flaky(*(timeout() for _ in range(10)))
        with self.assertRaises(RequestTimeoutError):
            await self.strategy(max_retries=2).execute_with_retry(func)
        self.assertEqual(len(func.calls), 3, "1 попытка + 2 повтора")

    async def test_exponential_backoff(self) -> None:
        func = Flaky(timeout(), timeout(), timeout())
        await self.strategy(base_delay=0.02, backoff_factor=2).execute_with_retry(func)
        spaced = gaps(func.calls)
        for actual, expected in zip(spaced, (0.02, 0.04, 0.08)):
            self.assertGreaterEqual(actual, expected - EPS)
            self.assertLess(actual, expected + 0.03)
        self.assertEqual([self.strategy(base_delay=1).retry_delay(timeout(), n) for n in (1, 2, 3, 4)], [1, 2, 4, 8])

    async def test_max_delay_caps_backoff(self) -> None:
        strategy = self.strategy(base_delay=1, backoff_factor=10, max_delay=5)
        self.assertEqual(strategy.retry_delay(timeout(), 3), 5)

    async def test_server_error_500_retried_only_once(self) -> None:
        func = Flaky(http(500), http(500), http(500))
        with self.assertRaises(ServerError):
            await self.strategy(max_retries=5).execute_with_retry(func)
        self.assertEqual(len(func.calls), 2)
        self.assertEqual(self.strategy().max_retries_for(ServerError), 1)

    async def test_limits_counted_per_error_type(self) -> None:
        func = Flaky(http(500), timeout(), timeout())  # 500 один раз — ещё можно, таймауты — свой счёт
        self.assertEqual(await self.strategy(max_retries=5).execute_with_retry(func), "ok")

    async def test_total_limit_across_error_types(self) -> None:
        func = Flaky(timeout(), network(), timeout(), network())
        with self.assertRaises(RequestTimeoutError):
            await self.strategy(max_retries=2).execute_with_retry(func)
        self.assertEqual(len(func.calls), 3, "max_retries — общий лимит, даже если типы ошибок чередуются")

    async def test_429_waits_longer_and_respects_retry_after(self) -> None:
        strategy = self.strategy(base_delay=0.01)
        self.assertEqual(strategy.retry_delay(http(503), 1), 0.01)
        self.assertEqual(strategy.retry_delay(http(429), 1), 0.04, "429 — в 4 раза дольше")
        self.assertEqual(strategy.retry_delay(http(429, retry_after=0.3), 1), 0.3, "Retry-After от сервера")
        self.assertEqual(strategy.retry_delay(http(503, retry_after=99), 1), 30, "но не больше max_delay")

    async def test_custom_retry_on_and_policies(self) -> None:
        only_network = self.strategy(retry_on=[NetworkError])
        func = Flaky(timeout())
        with self.assertRaises(RequestTimeoutError):
            await only_network.execute_with_retry(func)
        self.assertEqual(len(func.calls), 1)

        custom = self.strategy(max_retries=5, policies={NetworkError: RetryPolicy(max_retries=1, base_delay=0.05)})
        self.assertEqual(custom.max_retries_for(NetworkError), 1)
        self.assertEqual(custom.retry_delay(network(), 1), 0.05)
        self.assertEqual(custom.retry_delay(timeout(), 1), 0.01, "у других типов — общие настройки")

    async def test_attempt_and_timeout_scale_visible_inside(self) -> None:
        func = Flaky(timeout(), timeout())
        await self.strategy(timeout_factor=2).execute_with_retry(func)
        self.assertEqual([(c.attempt, c.timeout_scale) for c in func.contexts], [(1, 1), (2, 2), (3, 4)])
        self.assertEqual(current_retry().attempt, 1, "после вызова контекст сброшен")

    async def test_stats(self) -> None:
        strategy = self.strategy()
        await strategy.execute_with_retry(Flaky(timeout(), http(503)))                    # удалось с 3-й попытки
        await strategy.execute_with_retry(Flaky())                                         # сразу
        with self.assertRaises(PermanentError):
            await strategy.execute_with_retry(Flaky(http(404)))
        with self.assertRaises(ServerError):
            await strategy.execute_with_retry(Flaky(http(500), http(500)))
        stats = strategy.get_stats()
        self.assertEqual((stats["calls"], stats["succeeded"], stats["failed"]), (4, 2, 2))
        self.assertEqual((stats["attempts"], stats["retries"], stats["recovered"]), (7, 3, 1))
        self.assertEqual(stats["errors_by_type"], {"RequestTimeoutError": 1, "TransientError": 1,
                                                   "PermanentError": 1, "ServerError": 2})
        self.assertEqual(stats["permanent_errors"], {URL: "PermanentError: HTTP 404"})
        self.assertEqual(stats["gave_up"], {URL: "ServerError: HTTP 500"})
        self.assertGreaterEqual(stats["avg_retry_time"], 0.01 - EPS)

    async def test_every_attempt_logged(self) -> None:
        with self.assertLogs("crawler.retry", level="INFO") as logs:
            await self.strategy().execute_with_retry(Flaky(timeout()))
            with self.assertRaises(PermanentError):
                await self.strategy().execute_with_retry(Flaky(http(404)))
        text = "\n".join(logs.output)
        self.assertRegex(text, rf"🔁 {URL} — RequestTimeoutError: .*попытка 1 из 4, следующая через 0\.01 с")
        self.assertIn(f"✅ {URL} — успех с попытки 2", text)
        self.assertRegex(text, rf"❌ {URL} — PermanentError: HTTP 404; не повторяем")

    async def test_passing_coroutine_object_is_an_error(self) -> None:
        func = Flaky()
        coro = func()
        with self.assertRaises(TypeError):
            await self.strategy().execute_with_retry(coro)  # type: ignore[arg-type]
        await coro

    async def test_cancellation_not_retried(self) -> None:
        async def slow() -> None:
            await asyncio.sleep(10)
        task = asyncio.create_task(self.strategy().execute_with_retry(slow))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    def test_invalid_settings(self) -> None:
        for kwargs in ({"max_retries": -1}, {"backoff_factor": 0.5}, {"base_delay": -1},
                       {"timeout_factor": float("inf")}, {"max_retries": True}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                RetryStrategy(**kwargs)
        with self.assertRaises(TypeError):
            RetryStrategy(retry_on=["TransientError"])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            RetryStrategy(policies={TransientError: 3})  # type: ignore[dict-item]


# ─────────────────────────── CircuitBreaker ───────────────────────────

class TestCircuitBreaker(unittest.IsolatedAsyncioTestCase):
    def test_opens_on_high_failure_rate(self) -> None:
        breaker = CircuitBreaker(failure_threshold=0.5, min_requests=4, recovery_time=10)
        breaker.record_success("a.ru")
        breaker.record_failure("a.ru")
        breaker.record_failure("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.CLOSED, "запросов меньше min_requests")
        breaker.record_failure("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.OPEN)
        self.assertFalse(breaker.allow("a.ru"))
        self.assertTrue(breaker.allow("b.ru"), "другие домены не затронуты")
        self.assertGreater(breaker.retry_in("a.ru"), 9)

    def test_low_failure_rate_keeps_closed(self) -> None:
        breaker = CircuitBreaker(failure_threshold=0.5, min_requests=4)
        for failed in (True, False, False, False, True, False, False, False):  # не больше 40% ошибок
            (breaker.record_failure if failed else breaker.record_success)("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.CLOSED)

    async def test_old_failures_forgotten(self) -> None:
        breaker = CircuitBreaker(min_requests=2, window=0.05)
        breaker.record_failure("a.ru")
        await asyncio.sleep(0.07)
        breaker.record_failure("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.CLOSED)

    async def test_recovery_with_single_trial(self) -> None:
        breaker = CircuitBreaker(min_requests=1, recovery_time=0.05)
        breaker.record_failure("a.ru")
        self.assertFalse(breaker.allow("a.ru"))
        await asyncio.sleep(0.06)
        self.assertTrue(breaker.allow("a.ru"), "пауза прошла — пробный запрос")
        self.assertIs(breaker.state("a.ru"), CircuitState.HALF_OPEN)
        self.assertFalse(breaker.allow("a.ru"), "второй ждёт результата пробного")
        breaker.record_success("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.CLOSED)
        self.assertTrue(breaker.allow("a.ru"))

    async def test_failed_trial_reopens(self) -> None:
        breaker = CircuitBreaker(min_requests=1, recovery_time=0.05)
        breaker.record_failure("a.ru")
        await asyncio.sleep(0.06)
        self.assertTrue(breaker.allow("a.ru"))
        breaker.record_failure("a.ru")
        self.assertIs(breaker.state("a.ru"), CircuitState.OPEN)
        self.assertEqual(breaker.get_stats()["a.ru"]["times_opened"], 2)

    async def test_lost_trial_does_not_block_forever(self) -> None:
        breaker = CircuitBreaker(min_requests=1, recovery_time=0.03)
        breaker.record_failure("a.ru")
        await asyncio.sleep(0.04)
        self.assertTrue(breaker.allow("a.ru"))   # пробный запрос ушёл и пропал (например, отменён)
        await asyncio.sleep(0.04)
        self.assertTrue(breaker.allow("a.ru"), "через recovery_time разрешаем новый пробный")

    def test_invalid_settings(self) -> None:
        for kwargs in ({"failure_threshold": 0}, {"failure_threshold": 1.5}, {"min_requests": 0},
                       {"window": 0}, {"recovery_time": -1}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                CircuitBreaker(**kwargs)


# ─────────────────────────── краулер на локальном сервере ───────────────────────────

class ErrorSite:
    def __init__(self) -> None:
        self.hits: dict[str, list[float]] = {}
        self.fail_left: dict[str, int] = {}   # путь → сколько раз ещё ответить ошибкой
        self.slow_left = 0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/status/{code}", self.status)
        app.router.add_get("/flaky/{code}", self.flaky)
        app.router.add_get("/slow", self.slow)
        app.router.add_get("/{tail:.*}", self.page)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    def url(self, path: str) -> str:
        return self.base + path

    def count(self, path: str) -> int:
        return len(self.hits.get(path, []))

    def _note(self, request: web.Request) -> None:
        self.hits.setdefault(request.path, []).append(time.monotonic())

    async def status(self, request: web.Request) -> web.Response:
        self._note(request)
        code = int(request.match_info["code"])
        headers = {"Retry-After": "0.1"} if code == 429 else None
        return web.Response(status=code, text=f"status {code}", headers=headers)

    async def flaky(self, request: web.Request) -> web.Response:
        self._note(request)
        left = self.fail_left.get(request.path, 0)
        if left > 0:
            self.fail_left[request.path] = left - 1
            return web.Response(status=int(request.match_info["code"]), text="временно")
        return web.Response(content_type="text/html", text='<title>ok</title><a href="/next">next</a>')

    async def slow(self, request: web.Request) -> web.Response:
        """Первые slow_left запросов отвечают через 0.3 с, остальные сразу."""
        self._note(request)
        if self.slow_left > 0:
            self.slow_left -= 1
            await asyncio.sleep(0.3)
        return web.Response(content_type="text/html", text="<title>slow</title>")

    async def page(self, request: web.Request) -> web.Response:
        self._note(request)
        links = {"/": ['/flaky/503', '/status/404', '/status/500', '/ok']}.get(request.path, [])
        body = "".join(f'<a href="{link}">x</a>' for link in links)
        return web.Response(content_type="text/html", text=f"<title>{request.path}</title>{body}")


class TestCrawlerRetries(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.site = ErrorSite()
        await self.site.start()

    async def asyncTearDown(self) -> None:
        await self.site.stop()

    def crawler(self, max_retries: int = 3, *, breaker: CircuitBreaker | None = None, **kwargs) -> AsyncCrawler:
        strategy = RetryStrategy(max_retries, base_delay=0.02, **kwargs)
        return AsyncCrawler(max_concurrent=5, max_depth=1, connect_timeout=1, read_timeout=1, total_timeout=3,
                            retry_strategy=strategy, circuit_breaker=breaker)

    async def test_503_retried_until_success(self) -> None:
        self.site.fail_left["/flaky/503"] = 2
        async with self.crawler() as crawler:
            result = await crawler.fetch(self.site.url("/flaky/503"))
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(self.site.count("/flaky/503"), 3)
        self.assertEqual(crawler.retry_strategy.get_stats()["recovered"], 1)
        self.assertGreaterEqual(result.elapsed, 0.02 + 0.04 - EPS, "elapsed включает паузы между попытками")

    async def test_exponential_backoff_between_attempts(self) -> None:
        self.site.fail_left["/flaky/503"] = 3
        async with self.crawler(backoff_factor=2) as crawler:
            await crawler.fetch(self.site.url("/flaky/503"))
        spaced = gaps(self.site.hits["/flaky/503"])
        for actual, expected in zip(spaced, (0.02, 0.04, 0.08)):
            self.assertGreaterEqual(actual, expected - EPS)

    async def test_404_and_403_not_retried(self) -> None:
        async with self.crawler() as crawler:
            for code in (404, 403, 401):
                result = await crawler.fetch(self.site.url(f"/status/{code}"))
                self.assertIsInstance(result.error, PermanentError)
                self.assertEqual(self.site.count(f"/status/{code}"), 1)
        self.assertEqual(set(crawler.retry_strategy.get_stats()["permanent_errors"]),
                         {self.site.url(f"/status/{c}") for c in (404, 403, 401)})

    async def test_500_retried_limited_times(self) -> None:
        async with self.crawler(max_retries=5) as crawler:
            result = await crawler.fetch(self.site.url("/status/500"))
        self.assertIsInstance(result.error, ServerError)
        self.assertEqual(self.site.count("/status/500"), 2)
        self.assertEqual(result.attempts, 2)

    async def test_429_waits_retry_after(self) -> None:
        async with self.crawler(max_retries=1) as crawler:
            result = await crawler.fetch(self.site.url("/status/429"))
        self.assertIsInstance(result.error, TooManyRequestsError)
        self.assertGreaterEqual(gaps(self.site.hits["/status/429"])[0], 0.1 - EPS)

    async def test_timeout_retried_with_longer_timeout(self) -> None:
        self.site.slow_left = 5
        strategy = RetryStrategy(2, base_delay=0.01, timeout_factor=2)
        async with AsyncCrawler(read_timeout=0.2, total_timeout=3, retry_strategy=strategy) as crawler:
            result = await crawler.fetch(self.site.url("/slow"))
        self.assertTrue(result.ok, "1-я попытка: 0.2 с < 0.3 с — таймаут; 2-я: 0.4 с — успела")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(strategy.get_stats()["errors_by_type"], {"RequestTimeoutError": 1})

    async def test_timeout_without_retries_fails(self) -> None:
        self.site.slow_left = 5
        async with AsyncCrawler(read_timeout=0.2, retry_strategy=RetryStrategy(0)) as crawler:
            result = await crawler.fetch(self.site.url("/slow"))
        self.assertIsInstance(result.error, RequestTimeoutError)

    async def test_connection_refused_is_network_error_and_retried(self) -> None:
        url = self.site.url("/x")
        await self.site.stop()
        async with self.crawler(max_retries=2) as crawler:
            result = await crawler.fetch(url)
        self.assertIsInstance(result.error, NetworkError)
        self.assertEqual(result.attempts, 3)
        await self.site.start()

    async def test_spec_example_wrapping_fetch_url(self) -> None:
        self.site.fail_left["/flaky/503"] = 2
        strategy = RetryStrategy(max_retries=3, backoff_factor=2.0, retry_on=[TransientError, NetworkError],
                                 base_delay=0.01)
        async with AsyncCrawler() as crawler:
            html = await strategy.execute_with_retry(crawler.fetch_url, self.site.url("/flaky/503"))
        self.assertIn("ok", html)
        self.assertEqual(self.site.count("/flaky/503"), 3)

    async def test_circuit_breaker_stops_requests_to_failing_domain(self) -> None:
        breaker = CircuitBreaker(failure_threshold=0.5, min_requests=3, recovery_time=0.2)
        async with self.crawler(max_retries=0, breaker=breaker) as crawler:
            results = [await crawler.fetch(self.site.url("/status/503")) for _ in range(6)]
            self.assertEqual(self.site.count("/status/503"), 3, "после 3 ошибок домен отключён")
            self.assertIsInstance(results[-1].error, CircuitOpenError)

            await asyncio.sleep(0.25)
            ok = await crawler.fetch(self.site.url("/ok"))
        self.assertTrue(ok.ok, "через recovery_time пробный запрос прошёл, домен снова доступен")
        self.assertIs(breaker.state("127.0.0.1"), CircuitState.CLOSED)

    async def test_404_does_not_trip_breaker(self) -> None:
        breaker = CircuitBreaker(min_requests=2)
        async with self.crawler(max_retries=0, breaker=breaker) as crawler:
            for _ in range(5):
                await crawler.fetch(self.site.url("/status/404"))
        self.assertIs(breaker.state("127.0.0.1"), CircuitState.CLOSED)

    async def test_open_circuit_retried_after_recovery(self) -> None:
        breaker = CircuitBreaker(min_requests=1, recovery_time=0.1)
        self.site.fail_left["/flaky/503"] = 1
        async with self.crawler(max_retries=3, breaker=breaker) as crawler:
            result = await crawler.fetch(self.site.url("/flaky/503"))
        self.assertTrue(result.ok, "503 → домен отключён → повтор подождал recovery_time → успех")
        self.assertEqual(self.site.count("/flaky/503"), 2)

    async def test_crawl_saves_error_info(self) -> None:
        self.site.fail_left["/flaky/503"] = 1
        async with self.crawler() as crawler:
            results = await crawler.crawl([self.site.url("/")])
        self.assertIn(self.site.url("/flaky/503"), results, "временная ошибка вылечена повтором")
        self.assertEqual(set(crawler.failed_urls), {self.site.url("/status/404"), self.site.url("/status/500")})
        self.assertTrue(crawler.failed_urls[self.site.url("/status/404")].startswith("PermanentError"))

        errors = {e["url"]: e for e in crawler.errors}
        self.assertEqual(errors[self.site.url("/status/500")]["attempts"], 2)
        self.assertEqual(errors[self.site.url("/status/404")]["type"], "PermanentError")

        report = crawler.error_report()
        json.dumps(report, ensure_ascii=False)  # отчёт можно сохранить в файл
        self.assertEqual(report["recovered_by_retry"], 1)
        self.assertEqual(report["errors_by_type"], {"TransientError": 1, "PermanentError": 1, "ServerError": 2})
        self.assertEqual(crawler.get_stats()["retry"]["retries"], 2)

    async def test_parse_error_reported_and_crawl_continues(self) -> None:
        async with self.crawler() as crawler:
            original = crawler._parser.parse_html

            async def broken(html: str, url: str) -> dict:
                if url.endswith("/ok"):
                    raise RecursionError("слишком глубоко")
                return await original(html, url)

            with mock.patch.object(crawler._parser, "parse_html", broken):
                results = await crawler.crawl([self.site.url("/")])
        self.assertIn("ParseError", crawler.failed_urls[self.site.url("/ok")])
        self.assertIn(self.site.url("/"), results)
        self.assertEqual(self.site.count("/ok"), 1, "ParseError не повторяется: ответ тот же")

    async def test_fetch_url_raises_typed_errors(self) -> None:
        async with self.crawler(max_retries=0) as crawler:
            with self.assertRaises(PermanentError) as ctx:
                await crawler.fetch_url(self.site.url("/status/404"))
            self.assertEqual(ctx.exception.status, 404)
            with self.assertRaises(TransientError):
                await crawler.fetch_url(self.site.url("/status/503"))


class TestRobotsUnreachableTtl(unittest.IsolatedAsyncioTestCase):
    async def test_unreachable_robots_rechecked_soon(self) -> None:
        from crawler import RobotsParser
        answers = [(500, None), (200, "")]

        async def fetch_text(url: str):
            return answers.pop(0)

        robots = RobotsParser(fetch_text, cache_ttl=3600, unreachable_ttl=0.02)
        await robots.fetch_robots("https://s.ru/")
        self.assertFalse(robots.can_fetch("https://s.ru/page"))
        await asyncio.sleep(0.03)
        await robots.fetch_robots("https://s.ru/")
        self.assertTrue(robots.can_fetch("https://s.ru/page"), "сайт ожил — правила перечитаны")


if __name__ == "__main__":
    unittest.main()
