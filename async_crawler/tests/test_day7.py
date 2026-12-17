"""Тесты дня 7: статистика и отчёты, sitemap, конфиг, логирование, прогресс, CLI, AdvancedCrawler."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import io
import json
import logging
import tempfile
import unittest
from pathlib import Path

from aiohttp import web

from crawler import AdvancedCrawler, ConfigError, CrawlerConfig, CrawlerStats, SitemapParser, setup_logging, \
    teardown_logging
from crawler.cli import build_parser, config_from_args, main
from crawler.config import storage_for_output
from crawler.progress import estimate, format_bar
from crawler.sitemap import SitemapError, parse_sitemap
from crawler.storage import JSONStorage, SQLiteStorage

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def urlset(*urls: str) -> str:
    items = "".join(f"<url><loc>{u}</loc><lastmod>2026-01-01</lastmod></url>" for u in urls)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset {NS}>{items}</urlset>'


def index(*sitemaps: str) -> str:
    items = "".join(f"<sitemap><loc>{s}</loc></sitemap>" for s in sitemaps)
    return f'<?xml version="1.0" encoding="UTF-8"?><sitemapindex {NS}>{items}</sitemapindex>'


class TempDir(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        teardown_logging()
        logging.getLogger("crawler").propagate = False
        self._tmp.cleanup()


# ─────────────────────────── статистика и отчёты ───────────────────────────

class TestCrawlerStats(TempDir):
    def filled(self) -> CrawlerStats:
        stats = CrawlerStats(top_n=2)
        stats.start()
        for i in range(6):
            stats.record_success(f"https://a.ru/{i}", 200, elapsed=0.1 * (i + 1), depth=i % 2, content_type="text/html")
        stats.record_success("https://b.ru/", 200, elapsed=0.2)
        stats.record_failure("https://b.ru/x", 404, "PermanentError", elapsed=0.05)
        stats.record_failure("https://c.ru/", None, "NetworkError")
        stats.record_blocked("https://a.ru/private")
        stats.stop()
        return stats

    def test_summary(self) -> None:
        s = self.filled().summary()
        self.assertEqual((s["total_pages"], s["successful"], s["failed"], s["blocked"]), (9, 7, 2, 1))
        self.assertAlmostEqual(s["success_rate"], 7 / 9)
        self.assertEqual(s["status_codes"], {"200": 7, "404": 1, "нет ответа": 1})
        self.assertEqual(s["top_domains"], [{"domain": "a.ru", "pages": 6}, {"domain": "b.ru", "pages": 2}])
        self.assertEqual(s["error_types"], {"PermanentError": 1, "NetworkError": 1})
        self.assertEqual(s["depths"], {"0": 4, "1": 3})
        self.assertAlmostEqual(s["p50_response_time"], 0.2)
        self.assertAlmostEqual(s["p95_response_time"], 0.6)
        self.assertGreater(s["pages_per_sec"], 0)
        self.assertEqual(s["timeline"][-1]["pages"], 9)
        pages = [p["pages"] for p in s["timeline"]]
        self.assertEqual(pages, sorted(pages), "график «готово к моменту t» не убывает")

    async def test_elapsed_counts_only_running_time(self) -> None:
        stats = CrawlerStats()
        stats.start()
        await asyncio.sleep(0.05)
        stats.stop()
        await asyncio.sleep(0.1)
        self.assertLess(stats.elapsed, 0.09)
        stats.start()
        await asyncio.sleep(0.05)
        stats.stop()
        self.assertGreater(stats.elapsed, 0.09)

    def test_empty_summary(self) -> None:
        s = CrawlerStats().summary()
        self.assertEqual((s["total_pages"], s["pages_per_sec"], s["timeline"]), (0, 0.0, []))

    def test_export_json(self) -> None:
        path = self.filled().export_to_json(self.dir / "sub" / "stats.json")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["successful"], 7)

    def test_html_report(self) -> None:
        path = self.filled().export_to_html_report(self.dir / "report.html")
        html = path.read_text(encoding="utf-8")
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        for text in ("Статус-коды", "Топ доменов", "Ход обхода", "a.ru", "<svg", "<table>", "Таблица"):
            self.assertIn(text, html)
        self.assertNotIn("http://", html.replace('xmlns="http://www.w3.org', ""), "без внешних ресурсов")

    def test_html_report_escapes_untrusted_strings(self) -> None:
        stats = CrawlerStats()
        stats.record_failure('https://x.ru/"><script>alert(1)</script>', 500, "<img src=x onerror=alert(1)>")
        html = stats.export_to_html_report(self.dir / "r.html", extra={
            "<b>секция</b>": ["<script>evil()</script>"], "dict": {"<i>": "<u>"}}).read_text()
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<b>секция", html)
        self.assertIn("&lt;script&gt;", html)

    def test_empty_report_renders(self) -> None:
        html = CrawlerStats().export_to_html_report(self.dir / "r.html").read_text()
        self.assertIn("Нет данных", html)


# ─────────────────────────── sitemap ───────────────────────────

class TestSitemapParsing(unittest.TestCase):
    def test_urlset(self) -> None:
        self.assertEqual(parse_sitemap(urlset("https://s.ru/a", "https://s.ru/b")),
                         ("urlset", ["https://s.ru/a", "https://s.ru/b"]))

    def test_index(self) -> None:
        self.assertEqual(parse_sitemap(index("https://s.ru/1.xml")), ("index", ["https://s.ru/1.xml"]))

    def test_without_namespace_and_with_whitespace(self) -> None:
        text = "\n<urlset><url><loc>\n  https://s.ru/a \n</loc></url></urlset>"
        self.assertEqual(parse_sitemap(text), ("urlset", ["https://s.ru/a"]))

    def test_text_sitemap(self) -> None:
        self.assertEqual(parse_sitemap("https://s.ru/a\n\nhttps://s.ru/b\n"), ("urlset", ["https://s.ru/a", "https://s.ru/b"]))

    def test_invalid(self) -> None:
        for bad in ("<urlset><url>", "<html><body>не sitemap</body></html>", "просто текст"):
            with self.subTest(bad=bad[:20]), self.assertRaises(SitemapError):
                parse_sitemap(bad)

    def test_external_entities_not_resolved(self) -> None:
        xxe = ('<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
               f'<urlset {NS}><url><loc>https://s.ru/&x;</loc></url></urlset>')
        kind, urls = parse_sitemap(xxe)
        self.assertNotIn("root:", "".join(urls), "содержимое локального файла не подставлено")

    def test_billion_laughs_not_expanded(self) -> None:
        lol = '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">' + "".join(
            f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(8)) + ']>' \
            f'<urlset><url><loc>https://s.ru/&i;</loc></url></urlset>'
        try:
            _, urls = parse_sitemap(lol)
        except SitemapError:
            return
        self.assertLess(sum(map(len, urls)), 10_000)


class TestSitemapParser(unittest.IsolatedAsyncioTestCase):
    def fake(self, files: dict[str, str | None]):
        calls: list[str] = []

        async def fetch_text(url: str) -> str | None:
            calls.append(url)
            await asyncio.sleep(0)
            return files.get(url)
        return fetch_text, calls

    async def test_recursive_index(self) -> None:
        fetch, calls = self.fake({
            "https://s.ru/sitemap.xml": index("https://s.ru/a.xml", "https://s.ru/nested.xml"),
            "https://s.ru/a.xml": urlset("https://s.ru/1", "https://s.ru/2"),
            "https://s.ru/nested.xml": index("https://s.ru/b.xml"),
            "https://s.ru/b.xml": urlset("https://s.ru/2", "https://s.ru/3#frag"),
        })
        urls = await SitemapParser(fetch).fetch_sitemap("https://s.ru/sitemap.xml")
        self.assertEqual(sorted(urls), ["https://s.ru/1", "https://s.ru/2", "https://s.ru/3"])
        self.assertEqual(len(calls), 4)

    async def test_cycle_and_depth_limit(self) -> None:
        fetch, calls = self.fake({
            "https://s.ru/a.xml": index("https://s.ru/b.xml", "https://s.ru/page-list.xml"),
            "https://s.ru/b.xml": index("https://s.ru/a.xml"),  # цикл
            "https://s.ru/page-list.xml": urlset("https://s.ru/1"),
        })
        self.assertEqual(await SitemapParser(fetch).fetch_sitemap("https://s.ru/a.xml"), ["https://s.ru/1"])
        self.assertEqual(calls.count("https://s.ru/a.xml"), 1)

        parser = SitemapParser(fetch, max_depth=0)
        self.assertEqual(await parser.fetch_sitemap("https://s.ru/a.xml"), [])
        self.assertIn("https://s.ru/a.xml", parser.problems)

    async def test_limits_and_broken_children(self) -> None:
        fetch, _ = self.fake({
            "https://s.ru/i.xml": index("https://s.ru/ok.xml", "https://s.ru/missing.xml", "https://s.ru/bad.xml"),
            "https://s.ru/ok.xml": urlset(*(f"https://s.ru/{i}" for i in range(50))),
            "https://s.ru/bad.xml": "<urlset><url>",
        })
        parser = SitemapParser(fetch, max_urls=10)
        urls = await parser.fetch_sitemap("https://s.ru/i.xml")
        self.assertEqual(len(urls), 10)
        self.assertEqual(set(parser.problems), {"https://s.ru/missing.xml", "https://s.ru/bad.xml"})

    async def test_direct_download_with_gzip(self) -> None:
        app = web.Application()
        app.router.add_get("/sitemap.xml.gz", lambda r: web.Response(
            body=gzip.compress(urlset("https://s.ru/zipped").encode()), content_type="application/x-gzip"))
        app.router.add_get("/plain.xml", lambda r: web.Response(text=index(f"{base}/sitemap.xml.gz")))
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        try:
            self.assertEqual(await SitemapParser().fetch_sitemap(f"{base}/plain.xml"), ["https://s.ru/zipped"])
        finally:
            await runner.cleanup()


# ─────────────────────────── конфиг ───────────────────────────

class TestConfig(TempDir):
    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_yaml_and_defaults(self) -> None:
        path = self.write("c.yaml", "start:\n  urls: [https://s.ru/]\nlimits:\n  max_pages: 7\n"
                                    "storage:\n  - {format: sqlite, path: out/db.sqlite}\nlogging:\n  file: logs/c.log\n")
        config = CrawlerConfig.load(path)
        self.assertEqual(config.limits.max_pages, 7)
        self.assertEqual(config.limits.max_depth, 2, "не указано — значение по умолчанию")
        self.assertTrue(config.politeness.respect_robots)
        self.assertEqual(config.storage[0].path, str(self.dir / "out/db.sqlite"), "путь — от папки конфига")
        self.assertEqual(config.logging.file, str(self.dir / "logs/c.log"))

    def test_json(self) -> None:
        path = self.write("c.json", json.dumps({"politeness": {"rate_limit": 2}, "http": {"user_agent": ["A", "B"]}}))
        config = CrawlerConfig.load(path)
        self.assertEqual(config.politeness.rate_limit, 2.0)
        self.assertEqual(config.http.user_agent, ["A", "B"])

    def test_example_config_in_repo_is_valid(self) -> None:
        config = CrawlerConfig.load(Path(__file__).parent.parent / "config.yaml")
        self.assertTrue(config.start.urls)

    def test_errors_point_to_field(self) -> None:
        cases = {
            "limits:\n  max_page: 5\n": "limits: неизвестные ключи max_page",
            "limits:\n  max_pages: много\n": "limits.max_pages: ожидалось целое",
            "limits:\n  max_pages: 0\n": "limits.max_pages должен быть ≥ 1",
            "politeness:\n  respect_robots: yes please\n": "politeness.respect_robots: ожидалось true/false",
            "storage:\n  - {format: xml, path: a.xml}\n": "storage[0].format",
            "storage:\n  - {format: csv}\n": "storage[0]: не хватает ключей path",
            "start: [https://s.ru]\n": "start: ожидался словарь",
            "logging:\n  level: LOUD\n": "logging.level",
            "limits: {max_pages: 5\n": "синтаксическая ошибка",
        }
        for text, message in cases.items():
            with self.subTest(text=text), self.assertRaises(ConfigError) as ctx:
                CrawlerConfig.load(self.write("bad.yaml", text))
            self.assertIn(message, str(ctx.exception))

    def test_missing_file(self) -> None:
        with self.assertRaises(ConfigError):
            CrawlerConfig.load(self.dir / "nope.yaml")

    def test_output_format_by_extension(self) -> None:
        self.assertEqual([storage_for_output(f"r{ext}").format for ext in (".json", ".jsonl", ".csv", ".db")],
                         ["json", "jsonl", "csv", "sqlite"])
        with self.assertRaises(ConfigError):
            storage_for_output("r.xlsx")


# ─────────────────────────── логирование ───────────────────────────

class TestLogging(TempDir):
    def test_console_and_file_levels(self) -> None:
        console = io.StringIO()
        setup_logging(level="DEBUG", console_level="WARNING", file=self.dir / "c.log", stream=console)
        log = logging.getLogger("crawler.test")
        log.debug("подробность")
        log.warning("важное")
        teardown_logging()
        text = (self.dir / "c.log").read_text(encoding="utf-8")
        self.assertIn("DEBUG", text)
        self.assertIn("подробность", text)
        self.assertRegex(text, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} WARNING crawler\.test: важное")
        self.assertNotIn("подробность", console.getvalue())
        self.assertIn("важное", console.getvalue())

    def test_rotation(self) -> None:
        setup_logging(level="INFO", file=self.dir / "r.log", max_bytes=500, backup_count=2, stream=io.StringIO())
        for i in range(100):
            logging.getLogger("crawler").info("строка номер %d с текстом для ротации", i)
        teardown_logging()
        files = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(files, ["r.log", "r.log.1", "r.log.2"], "старше backup_count файлов не хранится")

    def test_json_format_and_no_duplicate_handlers(self) -> None:
        setup_logging(file=self.dir / "j.log", json_format=True, stream=io.StringIO())
        setup_logging(file=self.dir / "j.log", json_format=True, stream=io.StringIO())
        self.assertEqual(len(logging.getLogger("crawler").handlers), 3, "NullHandler + консоль + файл, без дублей")
        logging.getLogger("crawler.x").error("ошибка %s", "раз")
        teardown_logging()
        record = json.loads((self.dir / "j.log").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((record["level"], record["logger"], record["message"]), ("ERROR", "crawler.x", "ошибка раз"))


# ─────────────────────────── прогресс ───────────────────────────

class TestProgress(unittest.TestCase):
    STATS = {"processed": 20, "failed": 5, "queued": 300, "in_progress": 3, "limit": 100, "pages_per_sec": 5.0,
             "blocked": 2, "concurrency": {"active": 3}}

    def test_estimate(self) -> None:
        est = estimate(self.STATS)
        self.assertEqual((est["done"], est["total"], est["percent"], est["eta"]), (25, 100, 25.0, 15.0))
        small = estimate(self.STATS | {"limit": None, "queued": 5, "in_progress": 0})
        self.assertEqual(small["total"], 30, "без лимита — по известной работе")
        self.assertIsNone(estimate(self.STATS | {"pages_per_sec": 0})["eta"])

    def test_format(self) -> None:
        line = format_bar(self.STATS, width=10)
        self.assertIn("[██░░░░░░░░]  25.0% 25/100", line)
        for part in ("5.0 стр/с", "ещё 15 с", "активно 3", "❌ 5", "🚫 2"):
            self.assertIn(part, line)


# ─────────────────────────── сайт для CLI и AdvancedCrawler ───────────────────────────

class Site(TempDir):
    async def asyncSetUp(self) -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda r: web.Response(
            text=f"User-agent: *\nDisallow: /private\nSitemap: {self.base}/sitemap.xml\n"))
        app.router.add_get("/sitemap.xml", lambda r: web.Response(
            text=urlset(f"{self.base}/orphan", f"{self.base}/a")))
        app.router.add_get("/{tail:.*}", self.page)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def asyncTearDown(self) -> None:
        await self._runner.cleanup()

    async def page(self, request: web.Request) -> web.Response:
        links = {"/": ["/a", "/b", "/private/x", "/missing"], "/a": ["/c"], "/b": [], "/c": [], "/orphan": []}
        if request.path not in links:
            raise web.HTTPNotFound()
        body = "".join(f'<a href="{link}">x</a>' for link in links[request.path])
        return web.Response(content_type="text/html", text=f"<title>{request.path}</title>{body}")

    def config(self, **sections) -> CrawlerConfig:
        data = {"start": {"urls": [self.base + "/"]}, "progress": {"enabled": False},
                "retry": {"max_retries": 0}, "logging": {"console_level": "CRITICAL"}} | sections
        return CrawlerConfig.from_dict(data, base_dir=self.dir)


class TestAdvancedCrawler(Site):
    async def test_full_pipeline(self) -> None:
        config = self.config(storage=[{"format": "jsonl", "path": "p.jsonl"}, {"format": "sqlite", "path": "p.db"}],
                             report={"html": "r.html", "json": "s.json"},
                             logging={"file": "c.log", "level": "DEBUG", "console_level": "CRITICAL"})
        async with AdvancedCrawler(config) as crawler:
            await crawler.crawl()
            stats = crawler.get_stats()
        self.assertEqual((stats["total_pages"], stats["successful"], stats["failed"], stats["blocked"]), (5, 4, 1, 1))
        self.assertEqual(stats["status_codes"], {"200": 4, "404": 1})
        self.assertEqual(len([r async for r in JSONStorage.read(self.dir / "p.jsonl")]), 4)
        async with SQLiteStorage(self.dir / "p.db") as db:
            self.assertEqual(await db.count(), 4)
        report = json.loads((self.dir / "s.json").read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["successful"], 4)
        self.assertIn(self.base + "/missing", report["failed_urls"])
        self.assertIn(self.base + "/private/x", report["blocked_urls"])
        self.assertIn("Топ доменов", (self.dir / "r.html").read_text(encoding="utf-8"))
        self.assertIn("🏁 готово", (self.dir / "c.log").read_text(encoding="utf-8"))
        self.assertTrue(crawler.storage.storages[1].closed)

    async def test_from_config_file_and_spec_example(self) -> None:
        path = self.dir / "config.yaml"
        path.write_text(f"start:\n  urls: ['{self.base}/']\nprogress: {{enabled: false}}\n"
                        "logging: {console_level: CRITICAL}\n", encoding="utf-8")
        crawler = AdvancedCrawler.from_config(path)
        await crawler.crawl()
        stats = crawler.get_stats()
        self.assertEqual((stats["total_pages"], stats["successful"], stats["failed"]), (5, 4, 1))
        crawler.export_to_html_report(self.dir / "report.html")
        await crawler.close()
        self.assertTrue((self.dir / "report.html").exists())

    async def test_sitemap_as_url_source(self) -> None:
        config = self.config(start={"urls": [self.base + "/"], "discover_sitemaps": True},
                             limits={"max_depth": 0})
        async with AdvancedCrawler(config) as crawler:
            results = await crawler.crawl()
        self.assertIn(self.base + "/orphan", results, "страница, на которую нет ссылок, найдена через sitemap")
        self.assertEqual(crawler.sitemap_urls, [self.base + "/orphan", self.base + "/a"])

    async def test_no_start_urls(self) -> None:
        async with AdvancedCrawler(CrawlerConfig.from_dict({"progress": {"enabled": False}})) as crawler:
            with self.assertRaises(ValueError):
                await crawler.crawl()

    async def test_progress_callback_gets_eta_fields(self) -> None:
        reports: list[dict] = []
        config = self.config(progress={"enabled": True, "interval": 0.01})
        async with AdvancedCrawler(config, progress=reports.append) as crawler:
            await crawler.crawl()
        self.assertTrue(reports[-1]["finished"])
        self.assertEqual(estimate(reports[-1])["percent"], 100.0)


class TestCli(Site):
    def run_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(list(args))
        return code, out.getvalue()

    async def test_spec_command(self) -> None:
        output = self.dir / "results.json"
        code, out = await asyncio.to_thread(self.run_cli, "--urls", self.base + "/", "--max-pages", "100",
                                            "--output", str(output), "--quiet", "--report", str(self.dir / "r.html"))
        self.assertEqual(code, 0)
        self.assertIn("Обработано: 5 страниц, успешно 4", out)
        self.assertEqual(len(json.loads(output.read_text(encoding="utf-8"))), 4)
        self.assertTrue((self.dir / "r.html").exists())

    async def test_flags_override_config(self) -> None:
        config = self.dir / "c.yaml"
        config.write_text("limits: {max_pages: 50, max_depth: 3}\npoliteness: {respect_robots: true}\n")
        args = build_parser().parse_args(["--config", str(config), "--urls", "https://s.ru/", "--max-pages", "5",
                                          "--no-respect-robots", "--rate-limit", "2", "--output", "a.csv",
                                          "--output", "b.db"])
        result = config_from_args(args)
        self.assertEqual((result.limits.max_pages, result.limits.max_depth), (5, 3))
        self.assertFalse(result.politeness.respect_robots)
        self.assertEqual(result.politeness.rate_limit, 2.0)
        self.assertEqual([s.format for s in result.storage], ["csv", "sqlite"])

    async def test_bad_arguments_exit_with_code_2(self) -> None:
        for args in (["--max-pages", "0", "--urls", "https://s.ru"], [], ["--urls", "https://s.ru", "--output", "x.pdf"],
                     ["--urls", "https://s.ru", "--rate-limit", "-1"]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as ctx, \
                    contextlib.redirect_stderr(io.StringIO()):
                main(args)
            self.assertEqual(ctx.exception.code, 2)

    async def test_robots_respected_by_default(self) -> None:
        code, out = await asyncio.to_thread(self.run_cli, "--urls", self.base + "/", "--quiet")
        self.assertIn("заблокировано robots.txt 1", out)
        code, out = await asyncio.to_thread(self.run_cli, "--urls", self.base + "/", "--quiet", "--no-respect-robots")
        self.assertIn("заблокировано robots.txt 0", out)


if __name__ == "__main__":
    unittest.main()
