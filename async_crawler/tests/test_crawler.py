"""Тесты AsyncCrawler на локальном aiohttp-сервере: без интернета и с предсказуемыми задержками."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import socket
import time
import unittest

from aiohttp import web

from crawler import AsyncCrawler, ErrorKind, FetchError

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)


class LocalServer:
    def __init__(self) -> None:
        self.hits: dict[str, int] = {}   # сколько раз запросили каждый путь
        self.in_flight = 0               # сколько запросов обрабатывается прямо сейчас
        self.max_in_flight = 0
        self._runner: web.AppRunner | None = None
        self.base = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/ok", self.ok)
        app.router.add_get("/delay", self.delay)
        app.router.add_get("/status/{code}", self.status)
        app.router.add_get("/stall-headers", self.stall_headers)
        app.router.add_get("/stall-body", self.stall_body)
        app.router.add_get("/drip", self.drip)
        app.router.add_get("/bad-encoding", self.bad_encoding)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def url(self, path: str) -> str:
        return self.base + path

    def _count(self, request: web.Request) -> None:
        key = request.path_qs
        self.hits[key] = self.hits.get(key, 0) + 1

    async def ok(self, request: web.Request) -> web.Response:
        self._count(request)
        return web.Response(text=f"hello from {request.path_qs}")

    async def delay(self, request: web.Request) -> web.Response:
        """Ответ через ?s= секунд; заодно считает, сколько запросов идёт одновременно."""
        self._count(request)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(float(request.query.get("s", "0.1")))
        finally:
            self.in_flight -= 1
        return web.Response(text="slow ok")

    async def status(self, request: web.Request) -> web.Response:
        self._count(request)
        return web.Response(status=int(request.match_info["code"]), text="error page")

    async def stall_headers(self, request: web.Request) -> web.Response:
        """Соединение есть, но ответ не приходит."""
        await asyncio.sleep(5)
        return web.Response(text="too late")

    async def stall_body(self, request: web.Request) -> web.StreamResponse:
        """Заголовки 200 отправлены, а тело зависло."""
        response = web.StreamResponse()
        response.content_length = 100
        await response.prepare(request)
        await response.write(b"start...")
        await asyncio.sleep(5)
        return response

    async def drip(self, request: web.Request) -> web.StreamResponse:
        """Шлёт по байту каждые 0.05 с: read-таймаут не срабатывает, а общий — да."""
        response = web.StreamResponse()
        await response.prepare(request)
        try:
            for _ in range(100):
                await response.write(b".")
                await asyncio.sleep(0.05)
        except ConnectionResetError:
            pass  # клиент сдался по таймауту и закрыл соединение — так и задумано
        return response

    async def bad_encoding(self, request: web.Request) -> web.Response:
        return web.Response(body=b"ok \xff\xfe broken", content_type="text/html", charset="utf-8")


def free_port() -> int:
    """Порт, на котором точно никто не слушает: занять и сразу освободить."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class CrawlerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.server = LocalServer()
        await self.server.start()
        self.crawler = AsyncCrawler(max_concurrent=5, connect_timeout=1, read_timeout=1, total_timeout=3)

    async def asyncTearDown(self) -> None:
        await self.crawler.close()
        await self.server.stop()


class TestValidUrls(CrawlerTestCase):
    async def test_fetch_url_returns_text(self) -> None:
        text = await self.crawler.fetch_url(self.server.url("/ok"))
        self.assertEqual(text, "hello from /ok")

    async def test_fetch_urls_returns_dict_url_to_text(self) -> None:
        urls = [self.server.url(f"/ok?n={i}") for i in range(5)]
        pages = await self.crawler.fetch_urls(urls)
        self.assertEqual(set(pages), set(urls))
        self.assertEqual(pages[urls[2]], "hello from /ok?n=2")
        self.assertEqual(self.crawler.last_failures, {})

    async def test_empty_list(self) -> None:
        self.assertEqual(await self.crawler.fetch_urls([]), {})

    async def test_duplicates_fetched_once(self) -> None:
        url = self.server.url("/ok?dup=1")
        pages = await self.crawler.fetch_urls([url, url, " " + url + " "])
        self.assertEqual(list(pages), [url])
        self.assertEqual(self.server.hits["/ok?dup=1"], 1)

    async def test_bad_encoding_does_not_crash(self) -> None:
        text = await self.crawler.fetch_url(self.server.url("/bad-encoding"))
        self.assertIn("ok", text)
        self.assertIn("�", text)  # кривые байты заменены на «�», а не уронили загрузку

    async def test_fetch_all_gives_status_and_time(self) -> None:
        [result] = await self.crawler.fetch_all([self.server.url("/ok")])
        self.assertTrue(result.ok)
        self.assertEqual(result.status, 200)
        self.assertGreater(result.elapsed, 0)


class TestHttpErrors(CrawlerTestCase):
    async def test_404_raises_fetch_error_with_status(self) -> None:
        with self.assertRaises(FetchError) as ctx:
            await self.crawler.fetch_url(self.server.url("/status/404"))
        self.assertEqual(ctx.exception.kind, ErrorKind.HTTP)
        self.assertEqual(ctx.exception.status, 404)

    async def test_500_raises_fetch_error_with_status(self) -> None:
        with self.assertRaises(FetchError) as ctx:
            await self.crawler.fetch_url(self.server.url("/status/500"))
        self.assertEqual(ctx.exception.kind, ErrorKind.HTTP)
        self.assertEqual(ctx.exception.status, 500)

    async def test_error_page_body_not_returned_as_content(self) -> None:
        pages = await self.crawler.fetch_urls([self.server.url("/status/404")])
        self.assertEqual(pages, {})  # «error page» — не страница, которую мы просили


class TestNetworkErrors(CrawlerTestCase):
    async def test_connection_refused(self) -> None:
        with self.assertRaises(FetchError) as ctx:
            await self.crawler.fetch_url(f"http://127.0.0.1:{free_port()}/")
        self.assertEqual(ctx.exception.kind, ErrorKind.NETWORK)
        self.assertIsNone(ctx.exception.status)

    async def test_unknown_domain(self) -> None:
        # .invalid зарезервирован (RFC 2606) и никогда не резолвится
        with self.assertRaises(FetchError) as ctx:
            await self.crawler.fetch_url("http://no-such-host.invalid/")
        self.assertEqual(ctx.exception.kind, ErrorKind.NETWORK)

    async def test_invalid_urls_rejected_without_network(self) -> None:
        bad = ["ftp://example.com/file", "", "just text", "http://", "javascript:alert(1)", "file:///etc/passwd"]
        results = await self.crawler.fetch_all(bad)
        self.assertTrue(all(r.error and r.error.kind == ErrorKind.INVALID_URL for r in results))
        self.assertIsNone(self.crawler._session)  # ни одного запроса — сессия даже не создавалась


class TestTimeouts(CrawlerTestCase):
    async def test_read_timeout_before_headers(self) -> None:
        started = time.perf_counter()
        with self.assertRaises(FetchError) as ctx:
            await self.crawler.fetch_url(self.server.url("/stall-headers"))
        self.assertEqual(ctx.exception.kind, ErrorKind.TIMEOUT)
        self.assertLess(time.perf_counter() - started, 2)  # read_timeout=1, а не 5 с сервера

    async def test_read_timeout_in_body_keeps_status(self) -> None:
        [result] = await self.crawler.fetch_all([self.server.url("/stall-body")])
        self.assertEqual(result.error.kind, ErrorKind.TIMEOUT)
        self.assertIn("read", result.error.message)
        self.assertEqual(result.status, 200)  # заголовки успели прийти — это видно в результате

    async def test_total_timeout(self) -> None:
        crawler = AsyncCrawler(read_timeout=1, total_timeout=0.5)
        try:
            with self.assertRaises(FetchError) as ctx:
                await crawler.fetch_url(self.server.url("/drip"))
        finally:
            await crawler.close()
        self.assertEqual(ctx.exception.kind, ErrorKind.TIMEOUT)
        self.assertIn("total", ctx.exception.message)

    async def test_connect_timeout(self) -> None:
        # 10.255.255.1 — немаршрутизируемый адрес: SYN уходит в никуда.
        # Некоторые сети сразу отвечают «нет маршрута», тогда это сетевая ошибка, а не таймаут.
        crawler = AsyncCrawler(connect_timeout=0.3, total_timeout=2)
        try:
            started = time.perf_counter()
            with self.assertRaises(FetchError) as ctx:
                await crawler.fetch_url("http://10.255.255.1/")
        finally:
            await crawler.close()
        self.assertIn(ctx.exception.kind, (ErrorKind.TIMEOUT, ErrorKind.NETWORK))
        self.assertLess(time.perf_counter() - started, 1.5)


class TestErrorsDoNotCrash(CrawlerTestCase):
    async def test_mixed_batch_keeps_successes_and_records_every_failure(self) -> None:
        good = [self.server.url("/ok?a"), self.server.url("/ok?b")]
        bad = {
            self.server.url("/status/404"): ErrorKind.HTTP,
            self.server.url("/status/500"): ErrorKind.HTTP,
            self.server.url("/stall-headers"): ErrorKind.TIMEOUT,
            f"http://127.0.0.1:{free_port()}/": ErrorKind.NETWORK,
            "ftp://x": ErrorKind.INVALID_URL,
        }
        pages = await self.crawler.fetch_urls(good + list(bad))
        self.assertEqual(set(pages), set(good))
        failures = self.crawler.last_failures
        self.assertEqual({url: e.kind for url, e in failures.items()}, bad)

    async def test_failures_cannot_be_tampered_with(self) -> None:
        await self.crawler.fetch_urls([self.server.url("/status/404")])
        self.crawler.last_failures.clear()
        self.assertEqual(len(self.crawler.last_failures), 1)

    async def test_result_is_immutable(self) -> None:
        [result] = await self.crawler.fetch_all([self.server.url("/ok")])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.content = "подмена"  # type: ignore[misc]

    async def test_last_failures_reset_on_next_batch(self) -> None:
        await self.crawler.fetch_urls([self.server.url("/status/500")])
        await self.crawler.fetch_urls([self.server.url("/ok")])
        self.assertEqual(self.crawler.last_failures, {})

    async def test_crawler_usable_after_errors(self) -> None:
        await self.crawler.fetch_urls([self.server.url("/stall-headers"), "ftp://x"])
        self.assertEqual(await self.crawler.fetch_url(self.server.url("/ok")), "hello from /ok")


class TestConcurrency(CrawlerTestCase):
    async def test_parallel_faster_than_sequential(self) -> None:
        urls = [self.server.url(f"/delay?s=0.3&n={i}") for i in range(5)]

        sequential = AsyncCrawler(max_concurrent=1)
        try:
            started = time.perf_counter()
            await sequential.fetch_urls(urls)
            sequential_time = time.perf_counter() - started
        finally:
            await sequential.close()

        started = time.perf_counter()
        pages = await self.crawler.fetch_urls(urls)  # max_concurrent=5
        parallel_time = time.perf_counter() - started

        self.assertEqual(len(pages), 5)
        self.assertGreaterEqual(sequential_time, 1.5)  # 5 × 0.3
        self.assertLess(parallel_time, 0.6)            # ≈ 0.3: все пять сразу
        self.assertLess(parallel_time * 2.5, sequential_time)

    async def test_max_concurrent_is_respected(self) -> None:
        crawler = AsyncCrawler(max_concurrent=3)
        try:
            await crawler.fetch_urls([self.server.url(f"/delay?s=0.1&n={i}") for i in range(10)])
        finally:
            await crawler.close()
        self.assertEqual(self.server.max_in_flight, 3)

    async def test_limit_holds_even_with_own_gather(self) -> None:
        """Лимит в fetch(), а не в fetch_urls(): обойти его своим gather() нельзя."""
        crawler = AsyncCrawler(max_concurrent=2)
        try:
            await asyncio.gather(*(crawler.fetch_url(self.server.url(f"/delay?s=0.1&g={i}")) for i in range(6)))
        finally:
            await crawler.close()
        self.assertEqual(self.server.max_in_flight, 2)


class TestLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_async_with_closes_session(self) -> None:
        server = LocalServer()
        await server.start()
        try:
            async with AsyncCrawler() as crawler:
                await crawler.fetch_url(server.url("/ok"))
                session = crawler._session
            self.assertTrue(crawler.closed)
            self.assertTrue(session.closed)
        finally:
            await server.stop()

    async def test_close_twice_is_safe(self) -> None:
        crawler = AsyncCrawler()
        await crawler.close()
        await crawler.close()

    async def test_use_after_close_raises(self) -> None:
        crawler = AsyncCrawler()
        await crawler.close()
        with self.assertRaises(RuntimeError):
            await crawler.fetch_url("http://example.com")
        with self.assertRaises(RuntimeError):  # обычный RuntimeError, не ExceptionGroup
            await crawler.fetch_urls(["http://example.com"])

    async def test_bad_arguments(self) -> None:
        for value in (0, -1, 2.5, True, "10"):
            with self.subTest(max_concurrent=value), self.assertRaises(ValueError):
                AsyncCrawler(max_concurrent=value)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            AsyncCrawler(read_timeout=0)
        crawler = AsyncCrawler()
        try:
            with self.assertRaises(TypeError):
                await crawler.fetch_urls("http://example.com")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                await crawler.fetch_urls(["http://example.com", None])  # type: ignore[list-item]
            with self.assertRaises(TypeError):
                await crawler.fetch_url(42)  # type: ignore[arg-type]
        finally:
            await crawler.close()


class TestLogging(CrawlerTestCase):
    async def test_start_success_and_error_are_logged_with_url(self) -> None:
        ok, missing = self.server.url("/ok"), self.server.url("/status/404")
        with self.assertLogs("crawler", level="INFO") as logs:
            await self.crawler.fetch_urls([ok, missing])
        text = "\n".join(logs.output)
        self.assertIn(f"INFO:crawler:▶️  {ok}", text)
        self.assertIn(f"INFO:crawler:▶️  {missing}", text)
        self.assertRegex(text, rf"INFO:crawler:✅ {ok} — 200")
        self.assertRegex(text, rf"WARNING:crawler:⚠️  {missing} — http: HTTP 404")

    async def test_timeout_logged_with_kind(self) -> None:
        url = self.server.url("/stall-headers")
        with self.assertLogs("crawler", level="WARNING") as logs:
            await self.crawler.fetch_urls([url])
        self.assertIn(f"{url} — timeout", logs.output[0])


if __name__ == "__main__":
    unittest.main()
