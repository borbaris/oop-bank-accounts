"""Тесты дня 4: rate limiting, robots.txt, задержки, backoff, User-Agent."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import unittest

from aiohttp import web

from crawler import AsyncCrawler, ErrorKind, FetchError, RetryStrategy
from crawler.rate_limit import RateLimiter
from crawler.robots import RobotsMode, RobotsParser, RobotsRules, product_token

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

EPS = 0.01  # погрешность таймера


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:])]


# ─────────────────────────── RateLimiter ───────────────────────────

class TestRateLimiter(unittest.IsolatedAsyncioTestCase):
    async def stamps(self, limiter: RateLimiter, domains: list[str | None]) -> list[float]:
        """Параллельно запросить разрешения и вернуть моменты, когда каждое получено."""
        async def one(domain: str | None) -> float:
            await limiter.acquire(domain)
            return time.monotonic()
        return list(await asyncio.gather(*(one(d) for d in domains)))

    async def test_single_domain_spacing(self) -> None:
        limiter = RateLimiter(requests_per_second=20)
        times = sorted(await self.stamps(limiter, ["a.ru"] * 5))
        self.assertTrue(all(g >= 0.05 - EPS for g in gaps(times)), gaps(times))
        self.assertLess(times[-1] - times[0], 0.05 * 4 + 0.1)

    async def test_domains_have_separate_limits(self) -> None:
        limiter = RateLimiter(requests_per_second=5)
        times = await self.stamps(limiter, ["a.ru", "b.ru", "c.ru"])
        self.assertLess(max(times) - min(times), 0.05, "разные домены не ждут друг друга")

    async def test_global_limit_when_not_per_domain(self) -> None:
        limiter = RateLimiter(requests_per_second=20, per_domain=False)
        times = sorted(await self.stamps(limiter, ["a.ru", "b.ru", "c.ru"]))
        self.assertTrue(all(g >= 0.05 - EPS for g in gaps(times)))

    async def test_first_request_is_immediate(self) -> None:
        limiter = RateLimiter(requests_per_second=0.5)
        self.assertEqual(await limiter.acquire("a.ru"), 0)

    async def test_min_delay_wins_over_rate(self) -> None:
        limiter = RateLimiter(requests_per_second=100, min_delay=0.08)
        times = await self.stamps(limiter, ["a.ru"] * 3)
        self.assertTrue(all(g >= 0.08 - EPS for g in gaps(sorted(times))))
        self.assertEqual(limiter.base_interval, 0.08)

    async def test_no_rate_and_no_delay_means_no_waiting(self) -> None:
        limiter = RateLimiter(requests_per_second=None)
        times = await self.stamps(limiter, ["a.ru"] * 10)
        self.assertLess(max(times) - min(times), 0.02)

    async def test_jitter_adds_random_extra(self) -> None:
        limiter = RateLimiter(requests_per_second=None, min_delay=0.02, jitter=0.04, rng=random.Random(1))
        times = sorted(await self.stamps(limiter, ["a.ru"] * 6))
        spaced = gaps(times)
        self.assertTrue(all(0.02 - EPS <= g <= 0.06 + EPS for g in spaced), spaced)
        self.assertGreater(max(spaced) - min(spaced), 0.005, "паузы разные — значит, случайные")

    async def test_crawl_delay_for_one_domain(self) -> None:
        limiter = RateLimiter(requests_per_second=None)
        limiter.set_domain_delay("slow.ru", 0.1)
        slow = await self.stamps(limiter, ["slow.ru"] * 3)
        fast = await self.stamps(limiter, ["fast.ru"] * 3)
        self.assertTrue(all(g >= 0.1 - EPS for g in gaps(sorted(slow))))
        self.assertLess(max(fast) - min(fast), 0.02)
        self.assertEqual(limiter.interval_for("SLOW.ru"), 0.1)

    async def test_exponential_backoff_and_reset(self) -> None:
        limiter = RateLimiter(requests_per_second=None, backoff_base=0.05, max_backoff=0.15)
        self.assertEqual([limiter.report_failure("a.ru") for _ in range(4)], [0.05, 0.1, 0.15, 0.15])
        waited = await limiter.acquire("a.ru")
        self.assertGreater(waited, 0.1)
        self.assertEqual(await limiter.acquire("b.ru"), 0, "backoff только для домена с ошибками")
        limiter.report_success("a.ru")
        self.assertEqual(limiter.report_failure("a.ru"), 0.05, "после успеха отсчёт заново")

    async def test_retry_after_from_server(self) -> None:
        limiter = RateLimiter(backoff_base=10)
        self.assertEqual(limiter.report_failure("a.ru", retry_after=0.05), 0.05)

    async def test_stats(self) -> None:
        limiter = RateLimiter(requests_per_second=20)
        await self.stamps(limiter, ["a.ru"] * 4 + ["b.ru"] * 2)
        stats = limiter.get_stats()
        self.assertEqual(stats["requests"], 6)
        self.assertEqual(stats["domains"]["a.ru"]["requests"], 4)
        self.assertAlmostEqual(stats["domains"]["a.ru"]["avg_delay"], 0.05, delta=0.02)
        self.assertGreater(stats["current_rps"], 0)
        self.assertGreater(stats["avg_wait"], 0)

    def test_invalid_settings(self) -> None:
        for kwargs in ({"requests_per_second": 0}, {"requests_per_second": -1}, {"min_delay": -0.1},
                       {"jitter": float("nan")}, {"requests_per_second": True}, {"backoff_base": 0}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                RateLimiter(**kwargs)
        with self.assertRaises(TypeError):
            RateLimiter(per_domain="yes")  # type: ignore[arg-type]


# ─────────────────────────── разбор robots.txt ───────────────────────────

ROBOTS = """
# комментарий
User-agent: *
Disallow: /private/
Disallow: /tmp        # без слэша: /tmp, /tmp/x и /tmpfile
Allow: /private/public/
Disallow: /*.php$
Disallow: /search?
Crawl-delay: 0.5

User-agent: MyBot
User-agent: OtherBot
Disallow: /only-for-mybot
Crawl-delay: 2

user-agent: mybot
DISALLOW: /second-group
Sitemap: https://site.ru/sitemap.xml

User-agent: EvilBot
Disallow: /
"""


class TestRobotsRules(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = RobotsRules.parse(ROBOTS, "https://site.ru/robots.txt")

    def allowed(self, path: str, agent: str = "*") -> bool:
        return self.rules.can_fetch("https://site.ru" + path, agent)

    def test_disallow_and_allow_for_everyone(self) -> None:
        cases = {
            "/": True, "/about": True,
            "/private/": False, "/private/data": False,
            "/private/public/page": True,          # Allow длиннее Disallow — побеждает
            "/tmp": False, "/tmp/x": False, "/tmpfile": False,
            "/index.php": False, "/index.php?x=1": True,  # $ — конец пути
            "/search?q=1": False, "/search": True,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertIs(self.allowed(path), expected)

    def test_specific_agent_uses_only_its_groups(self) -> None:
        self.assertFalse(self.allowed("/only-for-mybot", "MyBot/1.0"))
        self.assertFalse(self.allowed("/second-group", "mybot"), "группы одного бота объединяются")
        self.assertTrue(self.allowed("/private/", "MyBot/1.0"), "правила * для MyBot не действуют")
        self.assertFalse(self.allowed("/only-for-mybot", "OtherBot"), "несколько User-agent у одной группы")
        self.assertTrue(self.allowed("/only-for-mybot", "Unknown"), "чужой бот получает правила *")
        self.assertFalse(self.allowed("/private/", "Unknown"))

    def test_disallow_everything(self) -> None:
        self.assertFalse(self.allowed("/", "EvilBot/2.0"))
        self.assertTrue(self.allowed("/robots.txt", "EvilBot"), "сам robots.txt читать можно всегда")

    def test_crawl_delay_per_agent(self) -> None:
        self.assertEqual(self.rules.crawl_delay("*"), 0.5)
        self.assertEqual(self.rules.crawl_delay("MyBot/1.0"), 2)
        self.assertEqual(self.rules.crawl_delay("EvilBot"), 0)

    def test_sitemaps_and_dict(self) -> None:
        data = self.rules.to_dict()
        self.assertEqual(data["sitemaps"], ["https://site.ru/sitemap.xml"])
        self.assertEqual(data["mode"], "rules")
        self.assertEqual(data["groups"][0]["allow"], ["/private/public/"])
        self.assertIn("/private/", data["groups"][0]["disallow"])

    def test_equal_length_allow_wins(self) -> None:
        rules = RobotsRules.parse("User-agent: *\nDisallow: /page\nAllow: /page\n")
        self.assertTrue(rules.can_fetch("https://s.ru/page"))

    def test_empty_disallow_allows_all_and_garbage_ignored(self) -> None:
        rules = RobotsRules.parse("Disallow: /before-agent\nUser-agent: *\nDisallow:\nCrawl-delay: abc\nкаша\n")
        self.assertTrue(rules.can_fetch("https://s.ru/before-agent"))
        self.assertTrue(rules.can_fetch("https://s.ru/anything"))
        self.assertEqual(rules.crawl_delay(), 0)

    def test_wildcard_in_middle(self) -> None:
        rules = RobotsRules.parse("User-agent: *\nDisallow: /*/edit\n")
        self.assertFalse(rules.can_fetch("https://s.ru/post/1/edit"))
        self.assertTrue(rules.can_fetch("https://s.ru/post/1"))

    def test_product_token(self) -> None:
        self.assertEqual(product_token("MyBot/1.0 (+https://bot.ru)"), "mybot")
        self.assertEqual(product_token("*"), "*")
        self.assertEqual(product_token("Google-Extended"), "google-extended")


# ─────────────────────────── загрузка и кэш robots.txt ───────────────────────────

class TestRobotsParser(unittest.IsolatedAsyncioTestCase):
    def fake(self, status: int | None, text: str | None = None, delay: float = 0.0):
        calls: list[str] = []

        async def fetch_text(url: str) -> tuple[int | None, str | None]:
            calls.append(url)
            await asyncio.sleep(delay)
            return status, text
        return fetch_text, calls

    async def test_fetch_and_check(self) -> None:
        fetch_text, calls = self.fake(200, ROBOTS)
        robots = RobotsParser(fetch_text)
        data = await robots.fetch_robots("https://site.ru/some/page")
        self.assertEqual(calls, ["https://site.ru/robots.txt"])
        self.assertEqual(data["status"], 200)
        self.assertFalse(robots.can_fetch("https://site.ru/private/x"))
        self.assertTrue(robots.can_fetch("https://site.ru/private/x", "MyBot"))
        self.assertEqual(robots.get_crawl_delay("MyBot", url="https://site.ru/"), 2)

    async def test_cached_per_site_and_loaded_once_under_concurrency(self) -> None:
        fetch_text, calls = self.fake(200, ROBOTS, delay=0.05)
        robots = RobotsParser(fetch_text)
        await asyncio.gather(*(robots.fetch_robots(f"https://site.ru/{i}") for i in range(10)))
        await robots.fetch_robots("https://SITE.ru/again")
        await robots.fetch_robots("https://other.ru/")
        await robots.fetch_robots("http://site.ru/")
        self.assertEqual(calls, ["https://site.ru/robots.txt", "https://other.ru/robots.txt",
                                 "http://site.ru/robots.txt"], "http и https — разные сайты")

    async def test_cache_expires(self) -> None:
        fetch_text, calls = self.fake(200, "")
        robots = RobotsParser(fetch_text, cache_ttl=0.02)
        await robots.fetch_robots("https://s.ru/")
        await asyncio.sleep(0.05)
        await robots.fetch_robots("https://s.ru/")
        self.assertEqual(len(calls), 2)

    async def test_missing_robots_allows_everything(self) -> None:
        for status in (404, 403, 410):
            with self.subTest(status=status):
                robots = RobotsParser(self.fake(status)[0])
                self.assertEqual((await robots.fetch_robots("https://s.ru/"))["mode"], RobotsMode.ALLOW_ALL)
                self.assertTrue(robots.can_fetch("https://s.ru/anything"))

    async def test_unreachable_robots_disallows_everything(self) -> None:
        for status in (500, 503, 429, None):
            with self.subTest(status=status):
                robots = RobotsParser(self.fake(status)[0])
                await robots.fetch_robots("https://s.ru/")
                self.assertFalse(robots.can_fetch("https://s.ru/anything"))
                self.assertTrue(robots.can_fetch("https://s.ru/robots.txt"))

    async def test_check_before_loading_is_an_error(self) -> None:
        robots = RobotsParser(self.fake(200, "")[0])
        with self.assertRaises(LookupError):
            robots.can_fetch("https://s.ru/")
        with self.assertRaises(ValueError):
            await robots.fetch_robots("ftp://s.ru/")


# ─────────────────────────── краулер на локальном сайте ───────────────────────────

SITE_ROBOTS = """User-agent: *
Disallow: /private/
Crawl-delay: 0.1

User-agent: BadBot
Disallow: /
"""

PAGES = {
    "/": ["/a", "/b", "/private/secret", "/private/other"],
    "/a": ["/c"],
    "/b": ["/c"],
    "/c": [],
}


class PoliteSite:
    def __init__(self) -> None:
        self.robots: tuple[int, str] = (200, SITE_ROBOTS)
        self.log: list[tuple[str, str, float]] = []   # (путь, User-Agent, время)
        self.flaky_left = 0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", self.robots_txt)
        app.router.add_get("/flaky", self.flaky)
        app.router.add_get("/busy", self.busy)
        app.router.add_get("/{tail:.*}", self.page)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        port = self._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{port}"
        self.other = f"http://localhost:{port}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    def _note(self, request: web.Request) -> None:
        self.log.append((request.path, request.headers.get("User-Agent", ""), time.monotonic()))

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.log]

    def times(self, skip_robots: bool = True) -> list[float]:
        return [t for path, _, t in self.log if not (skip_robots and path == "/robots.txt")]

    async def robots_txt(self, request: web.Request) -> web.Response:
        self._note(request)
        status, text = self.robots
        return web.Response(status=status, text=text)

    async def flaky(self, request: web.Request) -> web.Response:
        self._note(request)
        if self.flaky_left > 0:
            self.flaky_left -= 1
            raise web.HTTPServiceUnavailable()
        return web.Response(content_type="text/html", text="<title>ok</title>")

    async def busy(self, request: web.Request) -> web.Response:
        self._note(request)
        raise web.HTTPTooManyRequests(headers={"Retry-After": "0.15"})

    async def page(self, request: web.Request) -> web.Response:
        self._note(request)
        links = PAGES.get(request.path)
        if links is None and not request.path.startswith("/private/"):
            raise web.HTTPNotFound()
        body = "".join(f'<a href="{link}">x</a>' for link in links or [])
        return web.Response(content_type="text/html", text=f"<title>{request.path}</title>{body}")


class TestPoliteCrawler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.site = PoliteSite()
        await self.site.start()

    async def asyncTearDown(self) -> None:
        await self.site.stop()

    def crawler(self, **kwargs) -> AsyncCrawler:
        kwargs.setdefault("respect_robots", True)
        return AsyncCrawler(max_concurrent=5, max_depth=3, connect_timeout=1, read_timeout=2,
                            total_timeout=5, **kwargs)

    async def crawl(self, start: str = "/", **kwargs) -> AsyncCrawler:
        async with self.crawler(**kwargs) as crawler, asyncio.timeout(10):
            await crawler.crawl([self.site.base + start])
        return crawler

    async def test_disallowed_urls_blocked_and_logged(self) -> None:
        with self.assertLogs("crawler", level="WARNING") as logs:
            crawler = await self.crawl()
        self.assertNotIn("/private/secret", self.site.paths())
        self.assertEqual(set(crawler.blocked_urls), {self.site.base + "/private/secret",
                                                    self.site.base + "/private/other"})
        self.assertTrue(any("🚫" in line and "/private/secret" in line for line in logs.output))
        stats = crawler.get_stats()
        self.assertEqual((stats["blocked"], stats["robots_blocked_total"]), (2, 2))
        self.assertEqual(crawler.failed_urls, {}, "заблокированные — не ошибки")

    async def test_robots_txt_downloaded_once_per_site(self) -> None:
        await self.crawl()
        self.assertEqual(self.site.paths().count("/robots.txt"), 1)
        self.assertEqual(self.site.paths()[0], "/robots.txt", "сначала robots.txt, потом страницы")

    async def test_crawl_delay_respected(self) -> None:
        await self.crawl()
        spaced = gaps(self.site.times())
        self.assertEqual(len(spaced), 3)  # /, /a, /b, /c
        self.assertTrue(all(g >= 0.1 - EPS for g in spaced), spaced)

    async def test_ignoring_robots_when_disabled(self) -> None:
        crawler = await self.crawl(respect_robots=False)
        self.assertIn("/private/secret", self.site.paths())
        self.assertNotIn("/robots.txt", self.site.paths())
        self.assertEqual(crawler.blocked_urls, {})

    async def test_rules_for_specific_user_agent(self) -> None:
        crawler = await self.crawl(user_agent="BadBot/1.0")
        self.assertEqual(self.site.paths(), ["/robots.txt"])
        self.assertIn(self.site.base + "/", crawler.blocked_urls)

    async def test_missing_robots_allows_and_broken_robots_blocks(self) -> None:
        self.site.robots = (404, "")
        crawler = await self.crawl()
        self.assertIn("/private/secret", self.site.paths())
        self.assertEqual(crawler.blocked_urls, {})

        self.site.robots, self.site.log = (500, ""), []
        crawler = await self.crawl()
        self.assertEqual(self.site.paths(), ["/robots.txt"], "robots.txt 500 — не трогаем сайт")
        self.assertEqual(len(crawler.blocked_urls), 1)

    async def test_missing_robots_is_not_a_warning(self) -> None:
        self.site.robots = (404, "")
        with self.assertLogs("crawler", level="INFO") as logs:
            async with self.crawler() as crawler:
                await crawler.fetch(self.site.base + "/a")
                await crawler.fetch(self.site.base + "/missing")
        warnings = [line for line in logs.output if line.startswith(("WARNING", "ERROR"))]
        self.assertFalse(any("robots.txt" in line for line in warnings), warnings)
        self.assertTrue(any("/missing" in line for line in warnings), "обычный 404 — по-прежнему WARNING")

    async def test_fetch_url_also_respects_robots(self) -> None:
        async with self.crawler() as crawler:
            with self.assertRaises(FetchError) as ctx:
                await crawler.fetch_url(self.site.base + "/private/secret")
        self.assertIs(ctx.exception.kind, ErrorKind.ROBOTS)
        self.assertNotIn("/private/secret", self.site.paths())

    async def test_requests_per_second_single_domain(self) -> None:
        self.site.robots = (404, "")
        await self.crawl(requests_per_second=20, start="/a")
        spaced = gaps(self.site.times())
        self.assertTrue(spaced and all(g >= 0.05 - EPS for g in spaced), spaced)

    async def test_requests_per_second_two_domains_run_in_parallel(self) -> None:
        async with self.crawler(requests_per_second=5, respect_robots=False) as crawler:
            started = time.monotonic()
            await asyncio.gather(crawler.fetch(self.site.base + "/a"), crawler.fetch(self.site.other + "/a"),
                                 crawler.fetch(self.site.base + "/b"), crawler.fetch(self.site.other + "/b"))
            elapsed = time.monotonic() - started
        self.assertGreater(elapsed, 0.2 - EPS, "по 2 запроса на домен — одна пауза 0.2 с")
        self.assertLess(elapsed, 0.35, "домены ждут параллельно, а не по очереди (было бы 0.6)")

    async def test_min_delay(self) -> None:
        self.site.robots = (404, "")
        await self.crawl(requests_per_second=100, min_delay=0.08, start="/a")
        self.assertTrue(all(g >= 0.08 - EPS for g in gaps(self.site.times())))

    async def test_user_agent_sent_and_rotated(self) -> None:
        self.site.robots = (404, "")
        async with self.crawler(user_agent=["BotA/1.0", "BotB/1.0"]) as crawler:
            for path in ("/a", "/b", "/c"):
                await crawler.fetch(self.site.base + path)
        agents = [ua for path, ua, _ in self.site.log if path != "/robots.txt"]
        self.assertEqual(agents, ["BotA/1.0", "BotB/1.0", "BotA/1.0"])
        self.assertEqual(crawler.user_agent, "BotA/1.0")

    async def test_rotation_does_not_bypass_robots(self) -> None:
        async with self.crawler(user_agent=["GoodBot", "BadBot"]) as crawler:
            results = [await crawler.fetch(self.site.base + "/a") for _ in range(2)]
        self.assertEqual([r.ok for r in results], [True, False], "BadBot запрещено всё")

    async def test_retries_with_exponential_backoff(self) -> None:
        self.site.robots, self.site.flaky_left = (404, ""), 2
        async with self.crawler(retry_strategy=RetryStrategy(3, base_delay=0.05)) as crawler:
            result = await crawler.fetch(self.site.base + "/flaky")
        self.assertTrue(result.ok)
        spaced = gaps(self.site.times())
        self.assertEqual(len(spaced), 2)
        self.assertGreaterEqual(spaced[0], 0.05 - EPS)
        self.assertGreaterEqual(spaced[1], 0.1 - EPS, "вторая пауза вдвое длиннее")

    async def test_retries_give_up_after_limit(self) -> None:
        self.site.robots, self.site.flaky_left = (404, ""), 10
        async with self.crawler(retry_strategy=RetryStrategy(2, base_delay=0.01)) as crawler:
            result = await crawler.fetch(self.site.base + "/flaky")
        self.assertEqual(result.status, 503)
        self.assertEqual(self.site.paths().count("/flaky"), 3)

    async def test_404_not_retried(self) -> None:
        self.site.robots = (404, "")
        async with self.crawler(retry_strategy=RetryStrategy(3, base_delay=0.01)) as crawler:
            await crawler.fetch(self.site.base + "/missing")
        self.assertEqual(self.site.paths().count("/missing"), 1)

    async def test_retry_after_header_used(self) -> None:
        self.site.robots = (404, "")
        async with self.crawler(retry_strategy=RetryStrategy(1, base_delay=0.01)) as crawler, asyncio.timeout(2):
            await crawler.fetch(self.site.base + "/busy")
        spaced = gaps(self.site.times())
        self.assertGreaterEqual(spaced[0], 0.15 - EPS, "ждём столько, сколько попросил сервер")

    async def test_rate_stats_in_crawler(self) -> None:
        crawler = await self.crawl()
        rate = crawler.get_stats()["rate"]
        self.assertEqual(rate["requests"], 5)  # robots.txt + 4 страницы
        # паузы: robots.txt → / без ожидания (Crawl-delay ещё не известен), дальше 3 × 0.1
        self.assertAlmostEqual(rate["domains"]["127.0.0.1"]["avg_delay"], 0.3 / 4, delta=0.02)
        self.assertEqual(rate["domains"]["127.0.0.1"]["interval"], 0.1)

    def test_invalid_settings(self) -> None:
        for kwargs in ({"requests_per_second": 0}, {"min_delay": -1}, {"jitter": -1},
                       {"user_agent": ""}, {"user_agent": []}, {"user_agent": ["ok", ""]}):
            with self.subTest(**{k: repr(v) for k, v in kwargs.items()}), self.assertRaises(ValueError):
                AsyncCrawler(**kwargs)


if __name__ == "__main__":
    unittest.main()
