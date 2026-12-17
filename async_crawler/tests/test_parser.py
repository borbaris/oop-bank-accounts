"""Тесты дня 2: HTMLParser и AsyncCrawler.fetch_and_parse. Без интернета — локальный сервер."""

from __future__ import annotations

import asyncio

import logging
import unittest

from aiohttp import web
from bs4 import BeautifulSoup

from crawler import AsyncCrawler, HTMLParser

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

PAGE_URL = "https://site.ru/docs/page.html"

VALID_HTML = """<!doctype html>
<html lang="ru"><head>
  <title>  Мой
     сайт  </title>
  <meta name="Description" content="  Описание   страницы ">
  <meta name="keywords" content="python, html , ,парсинг">
  <script>var secret = "не текст";</script>
  <style>.hidden { display: none }</style>
</head>
<body>
  <h1>Главный</h1>
  <!-- комментарий не текст -->
  <article><p>Статья <b>жирная</b></p></article>
  <aside>Сбоку</aside>
  <h2>Раздел</h2><h3>Подраздел</h3><h4>не нужен</h4>
  <img src="cat.png" alt="  кот  "><img src="/dog.png"><img src="data:image/png;base64,AAAA">
  <table>
    <thead><tr><th>Имя</th><th>Год</th></tr></thead>
    <tbody>
      <tr><td>Анна</td><td>1990</td></tr>
      <tr><td>Олег <table><tr><td>вложенная</td></tr></table></td><td>1985</td></tr>
    </tbody>
  </table>
  <table><tr><td>без</td><td>заголовков</td></tr></table>
  <ul><li>один</li><li>два<ol><li>два-один</li></ol></li><li>  </li></ul>
</body></html>"""


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


class TestValidHtml(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.page = await HTMLParser().parse_html(VALID_HTML, PAGE_URL)

    async def test_result_has_all_fields(self) -> None:
        self.assertEqual(set(self.page), {"url", "title", "text", "links", "metadata", "images",
                                          "headings", "tables", "lists", "warnings"})
        self.assertEqual(self.page["url"], PAGE_URL)
        self.assertEqual(self.page["warnings"], [])

    async def test_title_and_metadata(self) -> None:
        self.assertEqual(self.page["title"], "Мой сайт")
        self.assertEqual(self.page["metadata"], {
            "title": "Мой сайт",
            "description": "Описание страницы",       # name="Description" — регистр не важен
            "keywords": ["python", "html", "парсинг"],  # пустые элементы выброшены
        })

    async def test_text_without_scripts_styles_and_comments(self) -> None:
        text = self.page["text"]
        self.assertTrue(text.startswith("Главный Статья жирная Сбоку"))
        for hidden in ("secret", "hidden", "комментарий", "Мой сайт"):  # title — в head, не в тексте
            self.assertNotIn(hidden, text)
        self.assertNotIn("  ", text)

    async def test_images(self) -> None:
        self.assertEqual(self.page["images"], [
            {"src": "https://site.ru/docs/cat.png", "alt": "кот"},
            {"src": "https://site.ru/dog.png", "alt": ""},
        ])  # data:-картинка пропущена

    async def test_headings_h1_to_h3_in_order(self) -> None:
        self.assertEqual(self.page["headings"], [
            {"level": 1, "text": "Главный"},
            {"level": 2, "text": "Раздел"},
            {"level": 3, "text": "Подраздел"},
        ])

    async def test_tables(self) -> None:
        outer, inner, plain = self.page["tables"]
        self.assertEqual(outer["headers"], ["Имя", "Год"])
        self.assertEqual(outer["rows"], [["Анна", "1990"], ["Олег", "1985"]])  # вложенная не подмешана
        self.assertEqual(inner, {"headers": [], "rows": [["вложенная"]]})
        self.assertEqual(plain, {"headers": [], "rows": [["без", "заголовков"]]})

    async def test_lists(self) -> None:
        self.assertEqual(self.page["lists"], [
            {"type": "ul", "items": ["один", "два"]},  # «два-один» — во вложенном, пустой пункт выброшен
            {"type": "ol", "items": ["два-один"]},
        ])

    async def test_text_with_selector(self) -> None:
        parser = HTMLParser()
        self.assertEqual(parser.extract_text(soup(VALID_HTML), "article"), "Статья жирная")
        self.assertEqual(parser.extract_text(soup(VALID_HTML), ".no-such-class"), "")
        with self.assertRaises(ValueError):
            parser.extract_text(soup(VALID_HTML), "p[[[")

    async def test_og_fallback(self) -> None:
        html = ('<head><meta property="og:title" content="OG заголовок">'
                '<meta property="og:description" content="OG описание"></head>')
        meta = HTMLParser().extract_metadata(soup(html))
        self.assertEqual((meta["title"], meta["description"]), ("OG заголовок", "OG описание"))


class TestLinks(unittest.TestCase):
    def links(self, body: str, base: str = PAGE_URL, **kwargs) -> list[str]:
        return HTMLParser().extract_links(soup(body), base, **kwargs)

    def test_relative_links_become_absolute(self) -> None:
        cases = {
            "/root": "https://site.ru/root",
            "same.html": "https://site.ru/docs/same.html",
            "./dot.html": "https://site.ru/docs/dot.html",
            "../up.html": "https://site.ru/up.html",
            "?q=1": "https://site.ru/docs/page.html?q=1",
            "//cdn.example.org/lib.js": "https://cdn.example.org/lib.js",  # схема от страницы
            "https://other.org": "https://other.org/",
        }
        for href, expected in cases.items():
            with self.subTest(href=href):
                self.assertEqual(self.links(f'<a href="{href}">x</a>'), [expected])

    def test_junk_links_are_dropped(self) -> None:
        junk = ["javascript:alert(1)", "JavaScript:void(0)", "mailto:a@b.ru", "tel:+79990000000",
                "data:text/html,<b>hi</b>", "ftp://files.org/x", "#top", "", "   ", "http://",
                "http://[::1", "http://site.ru:99999/", "http://site.ru:abc/"]
        body = "".join(f'<a href="{h}">x</a>' for h in junk) + "<a>без href</a>"
        self.assertEqual(self.links(body), [])

    def test_fragment_removed_and_duplicates_merged(self) -> None:
        body = ('<a href="/a#one">1</a><a href="/a#two">2</a><a href=" /a ">3</a>'
                '<a href="HTTPS://SITE.RU/a">4</a><a href="/b">5</a>')
        self.assertEqual(self.links(body), ["https://site.ru/a", "https://site.ru/b"])  # порядок сохранён

    def test_control_characters_in_href_ignored_like_browser(self) -> None:
        self.assertEqual(self.links('<a href="/pa\nge\t.html">x</a>'), ["https://site.ru/page.html"])

    def test_base_tag_changes_base(self) -> None:
        body = '<head><base href="https://cdn.site.ru/static/"></head><a href="x.css">x</a>'
        self.assertEqual(self.links(body), ["https://cdn.site.ru/static/x.css"])

    def test_invalid_base_tag_is_ignored(self) -> None:
        body = '<head><base href="javascript:evil()"></head><a href="x.html">x</a>'
        self.assertEqual(self.links(body), ["https://site.ru/docs/x.html"])

    def test_internal_only(self) -> None:
        body = '<a href="/in">1</a><a href="https://other.org/out">2</a><a href="https://sub.site.ru/s">3</a>'
        self.assertEqual(self.links(body, internal_only=True), ["https://site.ru/in"])
        self.assertEqual(len(self.links(body)), 3)

    def test_area_links_included(self) -> None:
        self.assertEqual(self.links('<map><area href="/zone"></map>'), ["https://site.ru/zone"])


class TestBrokenHtml(unittest.IsolatedAsyncioTestCase):
    async def parse(self, html: str) -> dict:
        return await HTMLParser().parse_html(html, "http://x.org/")

    async def test_unclosed_tags_still_parsed(self) -> None:
        page = await self.parse("<div><p>незакрыто <b>жирно <a href='/x'>ссылка<li>пункт")
        self.assertIn("незакрыто жирно ссылка", page["text"])
        self.assertEqual(page["links"], ["http://x.org/x"])

    async def test_garbage_does_not_crash(self) -> None:
        for html in ("<<<>>>&&&</title></body>", "<table><tr><td>1<td>2</table></tr>",
                     "<html><html><body><body>", "\x00\x01\x02<p>нули</p>", "</>"):
            with self.subTest(html=html):
                page = await self.parse(html)
                self.assertIsInstance(page["text"], str)

    async def test_empty_and_plain_text_produce_warnings(self) -> None:
        self.assertEqual((await self.parse(""))["warnings"], ["пустой документ"])
        page = await self.parse("просто текст")
        self.assertEqual(page["text"], "просто текст")
        self.assertIn("нет HTML-тегов", page["warnings"][0])

    async def test_missing_title_is_warned_and_logged(self) -> None:
        with self.assertLogs("crawler.parser", level="WARNING") as logs:
            page = await self.parse("<p>без заголовка</p>")
        self.assertIsNone(page["title"])
        self.assertIn("нет <title>", page["warnings"][0])
        self.assertIn("http://x.org/", logs.output[0])

    async def test_deep_nesting_does_not_hit_recursion_limit(self) -> None:
        page = await self.parse("<div>" * 50_000 + "глубоко")
        self.assertEqual(page["text"], "глубоко")

    async def test_partial_result_when_one_extractor_fails(self) -> None:
        parser = HTMLParser()

        def broken(*args, **kwargs):
            raise RuntimeError("сломалось")

        parser.extract_tables = broken  # type: ignore[method-assign]
        with self.assertLogs("crawler.parser", level="WARNING"):
            page = await parser.parse_html(VALID_HTML, PAGE_URL)
        self.assertEqual(page["tables"], [])  # пусто, но
        self.assertEqual(page["title"], "Мой сайт")  # всё остальное на месте
        self.assertEqual(len(page["links"]), 0)
        self.assertEqual(len(page["images"]), 2)
        self.assertEqual(page["warnings"], ["не удалось извлечь tables: RuntimeError: сломалось"])

    async def test_too_large_document_is_truncated(self) -> None:
        parser = HTMLParser(max_chars=100)
        page = await parser.parse_html("<title>t</title><p>" + "x" * 1000 + "</p><p>КОНЕЦ</p>", "http://x.org/")
        self.assertNotIn("КОНЕЦ", page["text"])
        self.assertIn("больше 100 символов", page["warnings"][0])

    async def test_wrong_types_rejected(self) -> None:
        parser = HTMLParser()
        with self.assertRaises(TypeError):
            await parser.parse_html(b"<p>bytes</p>", "http://x.org/")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            await parser.parse_html("<p>ok</p>", None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            HTMLParser(max_chars=0)


class TestInlineParsing(unittest.IsolatedAsyncioTestCase):
    async def test_small_documents_inline_large_in_thread(self) -> None:
        import threading
        seen: list[str] = []

        class Spy(HTMLParser):
            def _parse(self, html: str, url: str) -> dict:
                seen.append(threading.current_thread().name)
                return super()._parse(html, url)

        parser = Spy(inline_limit=100)
        await parser.parse_html("<title>мал</title>", PAGE_URL)
        await parser.parse_html("<title>вел</title>" + "<p>x</p>" * 50, PAGE_URL)
        self.assertEqual(seen[0], threading.current_thread().name, "маленький — в цикле событий")
        self.assertNotEqual(seen[1], threading.current_thread().name, "большой — в отдельном потоке")

    async def test_large_document_does_not_block_event_loop(self) -> None:
        html = "<title>t</title>" + "<p>abc <a href='/x'>x</a></p>" * 20_000
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.001)
                ticks += 1

        task = asyncio.create_task(ticker())
        await HTMLParser().parse_html(html, PAGE_URL)
        task.cancel()
        self.assertGreater(ticks, 5, "пока большой документ разбирается, цикл событий продолжает работать")


class LocalSite:
    """Мини-сайт: редирект, относительные ссылки, JSON и 404."""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/old", self.redirect)
        app.router.add_get("/docs/sub/page", self.deep_page)
        app.router.add_get("/api", self.json)
        app.router.add_get("/broken", self.broken)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    async def index(self, request: web.Request) -> web.Response:
        return web.Response(content_type="text/html", text=(
            "<title>Главная</title><h1>Привет</h1>"
            '<a href="/docs/sub/page">docs</a><a href="https://external.org/">ext</a>'
            '<img src="logo.png" alt="лого">'))

    async def redirect(self, request: web.Request) -> web.Response:
        raise web.HTTPFound("/docs/sub/page")

    async def deep_page(self, request: web.Request) -> web.Response:
        return web.Response(content_type="text/html",
                            text='<title>Глубокая</title><a href="next">next</a><a href="../up">up</a>')

    async def json(self, request: web.Request) -> web.Response:
        return web.json_response({"title": "не html"})

    async def broken(self, request: web.Request) -> web.Response:
        return web.Response(content_type="text/html",
                            text="<title>Битая</title><div><p><a href='x'>ссылка<table><tr><td>ячейка")


class TestFetchAndParse(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.site = LocalSite()
        await self.site.start()
        self.crawler = AsyncCrawler(max_concurrent=3, connect_timeout=1, read_timeout=1, total_timeout=3)

    async def asyncTearDown(self) -> None:
        await self.crawler.close()
        await self.site.stop()

    async def test_returns_required_fields(self) -> None:
        url = self.site.base + "/"
        page = await self.crawler.fetch_and_parse(url)
        self.assertEqual(page["url"], url)
        self.assertEqual(page["title"], "Главная")
        self.assertEqual(page["text"], "Привет docs ext")
        self.assertEqual(page["links"], [self.site.base + "/docs/sub/page", "https://external.org/"])
        self.assertEqual(page["metadata"]["title"], "Главная")
        self.assertEqual(page["images"], [{"src": self.site.base + "/logo.png", "alt": "лого"}])
        self.assertEqual((page["status"], page["error"]), (200, None))

    async def test_relative_links_resolved_against_url_after_redirect(self) -> None:
        page = await self.crawler.fetch_and_parse(self.site.base + "/old")
        self.assertEqual(page["url"], self.site.base + "/old")
        self.assertEqual(page["final_url"], self.site.base + "/docs/sub/page")
        # от /old получилось бы /next и /up — неверно
        self.assertEqual(page["links"], [self.site.base + "/docs/sub/next", self.site.base + "/docs/up"])

    async def test_broken_html_from_network(self) -> None:
        page = await self.crawler.fetch_and_parse(self.site.base + "/broken")
        self.assertEqual(page["title"], "Битая")
        self.assertEqual(page["links"], [self.site.base + "/x"])
        self.assertEqual(page["tables"], [{"headers": [], "rows": [["ячейка"]]}])
        self.assertIsNone(page["error"])

    async def test_non_html_response_warns(self) -> None:
        with self.assertLogs("crawler", level="WARNING"):
            page = await self.crawler.fetch_and_parse(self.site.base + "/api")
        self.assertIn("не HTML (application/json)", page["warnings"][0])
        self.assertIsNone(page["error"])

    async def test_fetch_errors_return_empty_page_with_error(self) -> None:
        page = await self.crawler.fetch_and_parse(self.site.base + "/missing")
        self.assertEqual(page["error"]["kind"], "http")
        self.assertEqual(page["status"], 404)
        self.assertEqual((page["title"], page["text"], page["links"]), (None, "", []))

        page = await self.crawler.fetch_and_parse("ftp://example.com/file")
        self.assertEqual(page["error"]["kind"], "invalid_url")

    async def test_result_contains_only_valid_absolute_http_links(self) -> None:
        page = await self.crawler.fetch_and_parse(self.site.base + "/")
        for link in page["links"]:
            self.assertRegex(link, r"^https?://[^/\s]+/")


if __name__ == "__main__":
    unittest.main()
