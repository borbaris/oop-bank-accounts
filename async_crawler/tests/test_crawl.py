"""Тесты дня 3: очередь, семафоры, фильтры и обход сайта на локальном сервере."""

from __future__ import annotations

import asyncio
import logging
import unittest
from unittest import mock

from aiohttp import web

from crawler import AsyncCrawler, CrawlerQueue, SemaphoreManager, UrlFilter
from crawler.filters import SkipReason

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)


class TestQueue(unittest.IsolatedAsyncioTestCase):
    async def drain(self, queue: CrawlerQueue) -> list[str]:
        taken = []
        while (url := await queue.get_next()) is not None:
            taken.append(url)
            queue.mark_processed(url)
        return taken

    async def test_higher_priority_first_and_fifo_within_priority(self) -> None:
        queue = CrawlerQueue()
        queue.add_url("https://s.ru/low", priority=-1)
        queue.add_url("https://s.ru/a")
        queue.add_url("https://s.ru/high", priority=5)
        queue.add_url("https://s.ru/b")
        self.assertEqual(await self.drain(queue), [
            "https://s.ru/high", "https://s.ru/a", "https://s.ru/b", "https://s.ru/low"])

    async def test_duplicates_rejected_after_normalization(self) -> None:
        queue = CrawlerQueue()
        self.assertTrue(queue.add_url("https://S.RU/page#top"))
        self.assertFalse(queue.add_url("https://s.ru/page"))
        self.assertFalse(queue.add_url("  https://s.ru/page#other  "))
        self.assertEqual(await self.drain(queue), ["https://s.ru/page"])
        self.assertFalse(queue.add_url("https://s.ru/page"), "обработанный URL снова в очередь не попадает")

    async def test_invalid_urls_not_queued(self) -> None:
        queue = CrawlerQueue()
        for bad in ("", "ftp://s.ru/f", "mailto:a@b.ru", "javascript:void(0)", "/relative", "http://"):
            with self.subTest(url=bad):
                self.assertFalse(queue.add_url(bad))
        self.assertEqual(len(queue), 0)
        with self.assertRaises(TypeError):
            queue.add_url(None)
        with self.assertRaises(TypeError):
            queue.add_url("https://s.ru/", priority="high")

    async def test_empty_queue_returns_none(self) -> None:
        self.assertIsNone(await CrawlerQueue().get_next())

    async def test_get_next_waits_while_page_in_progress(self) -> None:
        queue = CrawlerQueue()
        queue.add_url("https://s.ru/")
        first = await queue.get_next()
        waiter = asyncio.create_task(queue.get_next())
        await asyncio.sleep(0.05)
        self.assertFalse(waiter.done(), "очередь пуста, но страница ещё качается — ждём новых ссылок")

        queue.add_url("https://s.ru/found", depth=1)
        self.assertEqual(await asyncio.wait_for(waiter, 1), "https://s.ru/found")

        last = asyncio.create_task(queue.get_next())
        await asyncio.sleep(0.05)
        queue.mark_processed(first)
        queue.mark_processed("https://s.ru/found")
        self.assertIsNone(await asyncio.wait_for(last, 1), "всё обработано — работа закончена")

    async def test_mark_failed_and_stats(self) -> None:
        queue = CrawlerQueue()
        for path in ("a", "b", "c"):
            queue.add_url(f"https://s.ru/{path}")
        a, b = await queue.get_next(), await queue.get_next()
        queue.mark_processed(a)
        queue.mark_failed(b, "http: HTTP 404")
        self.assertEqual(queue.failed, {"https://s.ru/b": "http: HTTP 404"})
        stats = queue.get_stats()
        self.assertEqual((stats["processed"], stats["failed"], stats["queued"], stats["in_progress"]), (1, 1, 1, 0))
        self.assertEqual(stats["seen"], 3)

    async def test_mark_only_urls_in_progress(self) -> None:
        queue = CrawlerQueue()
        queue.add_url("https://s.ru/a")
        with self.assertRaises(ValueError):
            queue.mark_processed("https://s.ru/a")  # ещё не выдан
        url = await queue.get_next()
        queue.mark_processed(url)
        with self.assertRaises(ValueError):
            queue.mark_failed(url, "второй раз")
        with self.assertRaises(KeyError):
            queue.mark_processed("https://s.ru/unknown")

    async def test_limit_of_handed_out_urls(self) -> None:
        queue = CrawlerQueue(max_urls=2)
        for i in range(5):
            queue.add_url(f"https://s.ru/{i}")
        self.assertEqual(len(await self.drain(queue)), 2)
        self.assertEqual(queue.get_stats()["queued"], 3)

    async def test_mark_seen_removes_queued_url(self) -> None:
        queue = CrawlerQueue()
        queue.add_url("https://s.ru/a")
        queue.add_url("https://s.ru/b")
        queue.mark_seen("https://s.ru/b")   # например, /a редиректнул на /b
        queue.mark_seen("https://s.ru/c")
        self.assertEqual(await self.drain(queue), ["https://s.ru/a"])
        self.assertFalse(queue.add_url("https://s.ru/c"))

    async def test_busy_domain_does_not_block_other_domains(self) -> None:
        queue = CrawlerQueue(max_per_domain=1)
        for url in ("https://a.ru/1", "https://a.ru/2", "https://b.ru/1"):
            queue.add_url(url)
        self.assertEqual(await queue.get_next(), "https://a.ru/1")
        self.assertEqual(await queue.get_next(), "https://b.ru/1", "a.ru занят — выдаём ссылку b.ru")

        waiter = asyncio.create_task(queue.get_next())
        await asyncio.sleep(0.05)
        self.assertFalse(waiter.done(), "оба домена заняты — ждём")
        queue.mark_processed("https://a.ru/1")
        self.assertEqual(await asyncio.wait_for(waiter, 1), "https://a.ru/2")

    async def test_close_wakes_waiters(self) -> None:
        queue = CrawlerQueue()
        queue.add_url("https://s.ru/")
        await queue.get_next()
        waiter = asyncio.create_task(queue.get_next())
        await asyncio.sleep(0.01)
        queue.close()
        self.assertIsNone(await asyncio.wait_for(waiter, 1))


# ─────────────────────────── семафоры ───────────────────────────

class TestSemaphoreManager(unittest.IsolatedAsyncioTestCase):
    async def hold(self, manager: SemaphoreManager, url: str, release: asyncio.Event) -> None:
        async with manager.slot(url):
            await release.wait()

    async def test_global_limit(self) -> None:
        manager = SemaphoreManager(max_concurrent=3)
        release = asyncio.Event()
        tasks = [asyncio.create_task(self.hold(manager, f"https://site{i}.ru/", release)) for i in range(8)]
        await asyncio.sleep(0.05)
        self.assertEqual(manager.active, 3)
        self.assertEqual(manager.waiting, 5)
        self.assertEqual(manager.get_stats()["waited"], 5)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(manager.get_stats()["peak_active"], 3)

    async def test_per_domain_limit_does_not_block_other_domains(self) -> None:
        manager = SemaphoreManager(max_concurrent=10, max_per_domain=2)
        release = asyncio.Event()
        tasks = [asyncio.create_task(self.hold(manager, f"https://a.ru/{i}", release)) for i in range(5)]
        tasks.append(asyncio.create_task(self.hold(manager, "https://b.ru/", release)))
        await asyncio.sleep(0.05)
        self.assertEqual(manager.active_by_domain, {"a.ru": 2, "b.ru": 1})
        release.set()
        await asyncio.gather(*tasks)

    async def test_waiting_for_busy_domain_does_not_hold_global_slot(self) -> None:
        manager = SemaphoreManager(max_concurrent=2, max_per_domain=1)
        release = asyncio.Event()
        tasks = [asyncio.create_task(self.hold(manager, f"https://a.ru/{i}", release)) for i in range(3)]
        await asyncio.sleep(0.01)
        other = asyncio.create_task(self.hold(manager, "https://b.ru/", release))
        await asyncio.sleep(0.05)
        self.assertEqual(manager.active_by_domain, {"a.ru": 1, "b.ru": 1})
        release.set()
        await asyncio.gather(*tasks, other)

    async def test_slot_released_on_error_and_state_cleaned(self) -> None:
        manager = SemaphoreManager(max_concurrent=1)
        with self.assertRaises(RuntimeError):
            async with manager.slot("https://a.ru/"):
                raise RuntimeError("запрос упал")
        async with asyncio.timeout(1):
            async with manager.slot("https://a.ru/"):
                self.assertEqual(manager.active, 1)
        self.assertEqual((manager.active, manager.waiting, manager.active_by_domain), (0, 0, {}))

    def test_invalid_limits(self) -> None:
        for kwargs in ({"max_concurrent": 0}, {"max_concurrent": True}, {"max_concurrent": 2, "max_per_domain": 0}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                SemaphoreManager(**kwargs)


class TestUrlFilter(unittest.TestCase):
    def make(self, **kwargs) -> UrlFilter:
        url_filter = UrlFilter(**kwargs)
        url_filter.allow_host_of("https://site.ru/")
        return url_filter

    def test_same_domain_only(self) -> None:
        url_filter = self.make()
        self.assertIsNone(url_filter.skip_reason("https://site.ru/a"))
        self.assertIsNone(url_filter.skip_reason("http://www.site.ru/a"), "www. — тот же сайт")
        self.assertEqual(url_filter.skip_reason("https://other.ru/"), SkipReason.OTHER_DOMAIN)
        self.assertEqual(url_filter.skip_reason("https://blog.site.ru/"), SkipReason.OTHER_DOMAIN)
        self.assertIsNone(self.make(same_domain_only=False).skip_reason("https://other.ru/"))

    def test_exclude_patterns(self) -> None:
        url_filter = self.make(exclude_patterns=[r"/admin/", r"\?page="])
        self.assertEqual(url_filter.skip_reason("https://site.ru/admin/users"), SkipReason.EXCLUDED)
        self.assertEqual(url_filter.skip_reason("https://site.ru/list?page=2"), SkipReason.EXCLUDED)
        self.assertIsNone(url_filter.skip_reason("https://site.ru/list"))

    def test_include_patterns(self) -> None:
        url_filter = self.make(include_patterns=[r"/blog/", r"/news/"])
        self.assertIsNone(url_filter.skip_reason("https://site.ru/blog/post"))
        self.assertEqual(url_filter.skip_reason("https://site.ru/shop"), SkipReason.NOT_INCLUDED)

    def test_exclude_wins_over_include(self) -> None:
        url_filter = self.make(include_patterns=[r"/blog/"], exclude_patterns=[r"/draft"])
        self.assertEqual(url_filter.skip_reason("https://site.ru/blog/draft-1"), SkipReason.EXCLUDED)

    def test_binary_files_skipped(self) -> None:
        url_filter = self.make()
        self.assertEqual(url_filter.skip_reason("https://site.ru/report.PDF"), SkipReason.BINARY)
        self.assertIsNone(url_filter.skip_reason("https://site.ru/pdf-guide"))

    def test_bad_patterns_fail_early(self) -> None:
        with self.assertRaises(ValueError):
            UrlFilter(exclude_patterns=["(unclosed"])
        with self.assertRaises(TypeError):
            UrlFilter(include_patterns="/blog/")


SITE = {
    "/": ["/a", "/b", "/a#dup", "/?", "mailto:x@y.ru", "/files/doc.pdf",
          "/private/secret", "{other}/external", "/missing"],
    "/a": ["/a/1", "/a/2", "/"],
    "/b": ["/b/1", "/old"],
    "/a/1": ["/a/1/deep"],
    "/a/2": ["/a"],
    "/b/1": [],
    "/a/1/deep": ["/a/1/deep/deeper"],
    "/a/1/deep/deeper": [],
    "/private/secret": [],
    "/new": ["/a"],
}


class Site:
    def __init__(self) -> None:
        self.hits: dict[str, int] = {}
        self.in_flight = 0
        self.max_in_flight = 0
        self.delay = 0.0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/old", self.redirect)
        app.router.add_get("/jump", self.jump)
        app.router.add_get("/{tail:.*}", self.page)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.other = f"http://localhost:{self.port}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    def url(self, path: str) -> str:
        return self.base + path

    async def redirect(self, request: web.Request) -> web.Response:
        self.hits["/old"] = self.hits.get("/old", 0) + 1
        raise web.HTTPFound("/new")

    async def jump(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(self.base + "/")

    async def page(self, request: web.Request) -> web.Response:
        path = request.path
        self.hits[path] = self.hits.get(path, 0) + 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            if path.startswith("/slow/"):
                links = [f"/slow/{i}" for i in range(12)]
            elif path in SITE:
                links = [link.format(other=self.other) for link in SITE[path]]
            else:
                raise web.HTTPNotFound()
            body = "".join(f'<a href="{link}">{link}</a>' for link in links)
            return web.Response(content_type="text/html", text=f"<title>{path}</title>{body}")
        finally:
            self.in_flight -= 1


class TestCrawl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.site = Site()
        await self.site.start()

    async def asyncTearDown(self) -> None:
        await self.site.stop()

    async def crawl(self, max_depth: int = 2, *, max_concurrent: int = 5, max_per_domain: int | None = None,
                    start: list[str] | None = None, **kwargs) -> tuple[AsyncCrawler, dict]:
        crawler = AsyncCrawler(max_concurrent=max_concurrent, max_depth=max_depth, max_per_domain=max_per_domain,
                               connect_timeout=1, read_timeout=2, total_timeout=5)
        async with crawler, asyncio.timeout(10):
            results = await crawler.crawl(start or [self.site.url("/")], **kwargs)
        return crawler, results

    def paths(self, urls) -> set[str]:
        return {u.removeprefix(self.site.base) for u in urls}

    async def test_depth_limit(self) -> None:
        expected = {
            0: {"/"},
            1: {"/", "/a", "/b"},
            2: {"/", "/a", "/b", "/a/1", "/a/2", "/b/1", "/old"},
            3: {"/", "/a", "/b", "/a/1", "/a/2", "/b/1", "/old", "/a/1/deep"},
        }
        for depth, paths in expected.items():
            with self.subTest(max_depth=depth):
                crawler, _ = await self.crawl(depth, exclude_patterns=[r"/private/", r"/missing"])
                requested = self.paths(crawler.processed_urls) | self.paths(crawler.failed_urls)
                self.assertEqual(requested, paths)
                self.assertTrue(all(p["depth"] <= depth for p in crawler.processed_urls.values()))

    async def test_depth_recorded_for_each_page(self) -> None:
        crawler, results = await self.crawl(3, exclude_patterns=[r"/private/"])
        depths = {path: results[self.site.url(path)]["depth"] for path in ("/", "/a", "/a/1", "/a/1/deep")}
        self.assertEqual(depths, {"/": 0, "/a": 1, "/a/1": 2, "/a/1/deep": 3})
        self.assertGreater(crawler.get_stats()["skipped"]["too_deep"], 0)

    async def test_no_page_requested_twice(self) -> None:
        crawler, _ = await self.crawl(5)
        repeated = {path: n for path, n in self.site.hits.items() if n > 1}
        self.assertEqual(repeated, {}, "каждая страница запрошена один раз, несмотря на циклы /→/a→/")
        self.assertEqual(len(crawler.visited_urls), len(self.paths(crawler.visited_urls)))
        self.assertGreater(crawler.get_stats()["skipped"]["duplicate"], 0)

    async def test_redirect_target_not_fetched_again(self) -> None:
        crawler, results = await self.crawl(5, max_concurrent=1, start=[self.site.url("/old"), self.site.url("/new")])
        self.assertEqual(self.site.hits.get("/new"), 1)
        self.assertIn(self.site.url("/new"), crawler.visited_urls)
        self.assertEqual(results[self.site.url("/old")]["final_url"], self.site.url("/new"))

    async def test_same_domain_only(self) -> None:
        crawler, _ = await self.crawl(1)
        self.assertNotIn(self.site.other + "/external", crawler.visited_urls)
        self.assertEqual(crawler.get_stats()["skipped"]["other_domain"], 1)

        crawler, _ = await self.crawl(1, same_domain_only=False)
        self.assertIn(self.site.other + "/external", crawler.failed_urls, "чужой домен обойдён (там 404)")

    async def test_start_url_redirecting_to_other_host_keeps_that_site(self) -> None:
        _, results = await self.crawl(1, start=[self.site.other + "/jump"])
        self.assertIn(self.site.url("/a"), results, "сайт, куда редиректит стартовый URL, считается своим")

    async def test_exclude_and_include_patterns(self) -> None:
        crawler, _ = await self.crawl(3, exclude_patterns=[r"/private/", r"/b"])
        visited = self.paths(crawler.visited_urls)
        self.assertFalse(any(p.startswith(("/private", "/b")) for p in visited))

        crawler, _ = await self.crawl(3, include_patterns=[r"/a(/|$)"])
        self.assertEqual(self.paths(crawler.visited_urls), {"/", "/a", "/a/1", "/a/2", "/a/1/deep"},
                         "стартовый URL обходится, дальше — только ветка /a")

    async def test_binary_links_not_fetched(self) -> None:
        await self.crawl(1)
        self.assertNotIn("/files/doc.pdf", self.site.hits)

    async def test_failed_urls_collected_and_crawl_continues(self) -> None:
        crawler, results = await self.crawl(1)
        self.assertIn(self.site.url("/missing"), crawler.failed_urls)
        self.assertIn("404", crawler.failed_urls[self.site.url("/missing")])
        self.assertNotIn(self.site.url("/missing"), results)
        self.assertIn(self.site.url("/a"), results)

    async def test_max_pages(self) -> None:
        crawler, results = await self.crawl(5, max_pages=3)
        self.assertEqual(sum(self.site.hits.values()), 3)
        self.assertEqual(len(results) + len(crawler.failed_urls), 3)
        self.assertEqual(self.paths(results), {"/", "/a", "/b"}, "при лимите сначала обходятся ближние страницы")

    async def test_per_domain_semaphore_limits_server_load(self) -> None:
        self.site.delay = 0.05
        crawler, results = await self.crawl(1, max_concurrent=10, max_per_domain=2,
                                            start=[self.site.url("/slow/start")])
        self.assertEqual(len(results), 13)
        self.assertEqual(self.site.max_in_flight, 2)
        self.assertEqual(crawler.get_stats()["concurrency"]["peak_by_domain"], {"127.0.0.1": 2})

    async def test_busy_domain_does_not_stall_other_domain(self) -> None:
        self.site.delay = 0.05
        crawler, results = await self.crawl(
            1, max_concurrent=10, max_per_domain=2,
            start=[self.site.url("/slow/start"), self.site.other + "/slow/start"])
        self.assertEqual(len(results), 26)
        concurrency = crawler.get_stats()["concurrency"]
        self.assertEqual(concurrency["peak_by_domain"], {"127.0.0.1": 2, "localhost": 2})
        self.assertEqual(concurrency["peak_active"], 4, "два домена качаются одновременно")
        self.assertEqual(concurrency["waited"], 0, "воркеры не простаивают у семафора занятого домена")

    async def test_global_concurrency_used(self) -> None:
        self.site.delay = 0.05
        await self.crawl(1, max_concurrent=4, start=[self.site.url("/slow/start")])
        self.assertEqual(self.site.max_in_flight, 4)

    async def test_progress_reported(self) -> None:
        reports: list[dict] = []
        self.site.delay = 0.05
        crawler, _ = await self.crawl(1, max_concurrent=2, start=[self.site.url("/slow/start")],
                                      on_progress=reports.append, progress_interval=0.05)
        self.assertGreater(len(reports), 2)
        self.assertTrue(reports[-1]["finished"])
        self.assertFalse(reports[0]["finished"])
        for key in ("processed", "queued", "failed", "pages_per_sec", "elapsed"):
            self.assertIn(key, reports[0])
        self.assertEqual(reports[-1]["processed"], 13)
        self.assertEqual(reports[-1]["queued"], 0)
        self.assertGreater(reports[-1]["pages_per_sec"], 0)

    async def test_broken_progress_callback_does_not_stop_crawl(self) -> None:
        def broken(stats: dict) -> None:
            raise RuntimeError("сломанный вывод")
        _, results = await self.crawl(1, on_progress=broken, progress_interval=0.01)
        self.assertIn(self.site.url("/a"), results)

    async def test_unexpected_error_on_one_page_does_not_hang(self) -> None:
        original = AsyncCrawler.fetch_and_parse

        async def flaky(crawler: AsyncCrawler, url: str) -> dict:
            if url.endswith("/a"):
                raise RuntimeError("баг в разборе")
            return await original(crawler, url)

        with mock.patch.object(AsyncCrawler, "fetch_and_parse", flaky):
            crawler, results = await self.crawl(2)
        self.assertIn("RuntimeError", crawler.failed_urls[self.site.url("/a")])
        self.assertIn(self.site.url("/b/1"), results)

    async def test_each_crawl_starts_with_fresh_state(self) -> None:
        crawler = AsyncCrawler(max_concurrent=3, max_depth=0)
        async with crawler:
            await crawler.crawl([self.site.url("/a")])
            await crawler.crawl([self.site.url("/b")])
        self.assertEqual(self.paths(crawler.visited_urls), {"/b"})

    async def test_state_cannot_be_changed_from_outside(self) -> None:
        crawler, _ = await self.crawl(1)
        crawler.visited_urls.clear()
        crawler.processed_urls.clear()
        crawler.failed_urls.clear()
        self.assertTrue(crawler.visited_urls and crawler.processed_urls and crawler.failed_urls)

    async def test_second_concurrent_crawl_rejected(self) -> None:
        self.site.delay = 0.1
        async with AsyncCrawler(max_depth=0) as crawler:
            first = asyncio.create_task(crawler.crawl([self.site.url("/")]))
            await asyncio.sleep(0.02)
            with self.assertRaises(RuntimeError):
                await crawler.crawl([self.site.url("/a")])
            await first

    async def test_invalid_arguments(self) -> None:
        async with AsyncCrawler() as crawler:
            with self.assertRaises(TypeError):
                await crawler.crawl("https://s.ru/")
            for bad in (0, -1, True):
                with self.subTest(max_pages=bad), self.assertRaises(ValueError):
                    await crawler.crawl(["https://s.ru/"], max_pages=bad)
            with self.assertRaises(ValueError):
                await crawler.crawl(["https://s.ru/"], exclude_patterns=["[bad"])
        for bad in (-1, 1.5, True):
            with self.subTest(max_depth=bad), self.assertRaises(ValueError):
                AsyncCrawler(max_depth=bad)

    async def test_no_valid_start_urls(self) -> None:
        async with AsyncCrawler() as crawler, asyncio.timeout(2):
            self.assertEqual(await crawler.crawl(["ftp://s.ru/", "not a url"]), {})


if __name__ == "__main__":
    unittest.main()
