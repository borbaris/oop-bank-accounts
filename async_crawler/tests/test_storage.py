"""Тесты дня 6: JSON / CSV / SQLite хранилища, ошибки записи, целостность, интеграция с краулером."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from crawler import AsyncCrawler, RetryStrategy
from crawler.storage import (RECORD_FIELDS, CSVStorage, JSONStorage, MultiStorage, SQLiteStorage,
                             normalize_record, page_to_record)

logging.getLogger("crawler").propagate = False
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

TRICKY_TEXT = 'Кавычки "вот", запятые, точка;с запятой\nперевод строки\r\nи таб\t, эмодзи 🕷️, обратный слэш \\'


def record(i: int = 1, **overrides: Any) -> dict[str, Any]:
    data = {
        "url": f"https://site.ru/page/{i}",
        "title": f"Страница {i}",
        "text": TRICKY_TEXT,
        "links": [f"https://site.ru/page/{i + 1}", "https://site.ru/"],
        "metadata": {"title": f"Страница {i}", "description": "описание", "keywords": ["a", "б"]},
        "crawled_at": datetime(2026, 12, 14, 10, 0, i % 60, tzinfo=UTC),
        "status_code": 200,
        "content_type": "text/html",
    }
    return data | overrides


class TempDir(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


# ─────────────────────────── формат записи ───────────────────────────

class TestRecordFormat(unittest.TestCase):
    def test_standard_fields_and_defaults(self) -> None:
        normalized = normalize_record({"url": "https://s.ru/", "extra": "лишнее"})
        self.assertEqual(tuple(normalized), RECORD_FIELDS)
        self.assertEqual((normalized["text"], normalized["links"], normalized["metadata"]), ("", [], {}))
        self.assertIsNotNone(normalized["crawled_at"].tzinfo)

    def test_crawled_at_from_string_and_naive(self) -> None:
        self.assertEqual(normalize_record({"url": "u", "crawled_at": "2026-12-14T10:00:00+03:00"})["crawled_at"],
                         datetime(2026, 12, 14, 7, 0, tzinfo=UTC))
        self.assertEqual(normalize_record({"url": "u", "crawled_at": datetime(2026, 1, 1)})["crawled_at"].tzinfo, UTC)

    def test_invalid_records(self) -> None:
        for bad in ({}, {"url": ""}, {"url": 1}, {"url": "u", "links": "https://x"}, {"url": "u", "links": [1]},
                    {"url": "u", "metadata": []}, {"url": "u", "status_code": "200"},
                    {"url": "u", "status_code": True}, {"url": "u", "crawled_at": "вчера"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_record(bad)
        with self.assertRaises(TypeError):
            normalize_record([("url", "u")])  # type: ignore[arg-type]

    def test_page_to_record(self) -> None:
        page = {"url": "https://s.ru/", "title": "T", "text": "x", "links": [], "metadata": {}, "status": 200,
                "content_type": "text/html", "crawled_at": "2026-12-14T10:00:00+00:00", "images": [], "depth": 1}
        self.assertEqual(page_to_record(page)["status_code"], 200)
        self.assertNotIn("images", page_to_record(page))


# ─────────────────────────── JSON ───────────────────────────

class TestJSONStorage(TempDir):
    async def read(self, path: Path) -> list[dict]:
        return [r async for r in JSONStorage.read(path)]

    async def test_json_lines_round_trip(self) -> None:
        path = self.dir / "out.jsonl"
        originals = [record(i) for i in range(5)]
        async with JSONStorage(path, batch_size=2) as storage:
            await storage.save_many(originals)
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 5, "одна запись — одна строка, даже с переводами строк в тексте")
        self.assertEqual(await self.read(path), [normalize_record(r) for r in originals])
        self.assertIn("🕷️", lines[0], "ensure_ascii=False: текст читаем глазами")
        self.assertEqual(storage.get_stats()["batches"], 3)

    async def test_pretty_json_array(self) -> None:
        path = self.dir / "out.json"
        async with JSONStorage(path, lines=False, indent=2, batch_size=2) as storage:
            await storage.save_many(record(i) for i in range(3))
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        self.assertEqual([d["url"] for d in data], [record(i)["url"] for i in range(3)])
        self.assertIn('\n    "title": ', text, "форматированный вывод с отступами")
        self.assertEqual(len(await self.read(path)), 3)

    async def test_empty_storage_creates_valid_files(self) -> None:
        async with JSONStorage(self.dir / "empty.json", lines=False):
            pass
        self.assertEqual(json.loads((self.dir / "empty.json").read_text()), [])
        async with JSONStorage(self.dir / "empty.jsonl"):
            pass
        self.assertEqual((self.dir / "empty.jsonl").read_text(), "")

    async def test_append_to_json_lines(self) -> None:
        path = self.dir / "out.jsonl"
        async with JSONStorage(path) as storage:
            await storage.save(record(1))
        async with JSONStorage(path, append=True) as storage:
            await storage.save(record(2))
        self.assertEqual([r["url"] for r in await self.read(path)], [record(1)["url"], record(2)["url"]])
        with self.assertRaises(ValueError):
            JSONStorage(path, lines=False, append=True)

    async def test_buffering_and_flush_interval(self) -> None:
        path = self.dir / "out.jsonl"
        storage = JSONStorage(path, batch_size=10, flush_interval=0.05)
        await storage.save(record(1))
        self.assertFalse(path.exists(), "одна запись ещё в буфере")
        self.assertEqual(storage.get_stats()["pending"], 1)
        await asyncio.sleep(0.06)
        await storage.save(record(2))
        self.assertEqual(len(path.read_text().splitlines()), 2, "прошёл flush_interval — буфер записан")
        await storage.close()

    async def test_large_volume_streamed(self) -> None:
        path = self.dir / "big.jsonl"
        async with JSONStorage(path, batch_size=500) as storage:
            for i in range(3000):
                await storage.save(record(i, text="x" * 200))
        count = 0
        async for item in JSONStorage.read(path):
            count += 1
            self.assertEqual(item["url"], f"https://site.ru/page/{count - 1}")
        self.assertEqual(count, 3000)
        self.assertEqual(storage.get_stats()["batches"], 6)

    async def test_concurrent_saves_do_not_interleave(self) -> None:
        path = self.dir / "out.jsonl"
        async with JSONStorage(path, batch_size=3) as storage:
            await asyncio.gather(*(storage.save(record(i)) for i in range(50)))
        urls = [r["url"] for r in await self.read(path)]
        self.assertEqual(sorted(urls), sorted(record(i)["url"] for i in range(50)))

    async def test_save_after_close_rejected(self) -> None:
        storage = JSONStorage(self.dir / "x.jsonl")
        await storage.close()
        with self.assertRaises(RuntimeError):
            await storage.save(record())
        await storage.close()  # повторное закрытие безопасно


# ─────────────────────────── CSV ───────────────────────────

class TestCSVStorage(TempDir):
    async def test_auto_headers_and_round_trip(self) -> None:
        path = self.dir / "out.csv"
        originals = [record(i) for i in range(3)]
        async with CSVStorage(path, batch_size=2) as storage:
            await storage.save_many(originals)
        with path.open(encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], list(RECORD_FIELDS), "заголовки определены автоматически")
        self.assertEqual(len(rows), 4, "заголовок один раз, хотя пачек две")
        self.assertEqual(await CSVStorage.read(path), [normalize_record(r) for r in originals])

    async def test_special_characters_survive(self) -> None:
        path = self.dir / "out.csv"
        async with CSVStorage(path) as storage:
            await storage.save(record(1, title='Заголовок, с "кавычками"\nи переносом'))
        restored = (await CSVStorage.read(path))[0]
        self.assertEqual(restored["title"], 'Заголовок, с "кавычками"\nи переносом')
        self.assertEqual(restored["text"], TRICKY_TEXT)

    async def test_other_encoding_and_delimiter(self) -> None:
        path = self.dir / "excel.csv"
        async with CSVStorage(path, encoding="cp1251", delimiter=";") as storage:
            await storage.save(record(1, text="Привет; мир 😀"))
        raw = path.read_bytes()
        self.assertIn("Привет".encode("cp1251"), raw)
        restored = (await CSVStorage.read(path, encoding="cp1251", delimiter=";"))[0]
        self.assertEqual(restored["text"], "Привет; мир ?", "эмодзи нет в cp1251 — заменено на ?")
        self.assertEqual(storage.get_stats()["replaced_rows"], 1)

    async def test_utf8_bom_for_excel(self) -> None:
        path = self.dir / "excel.csv"
        async with CSVStorage(path, encoding="utf-8-sig") as storage:
            await storage.save(record(1))
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))

    async def test_append_keeps_existing_header(self) -> None:
        path = self.dir / "out.csv"
        async with CSVStorage(path) as storage:
            await storage.save(record(1))
        async with CSVStorage(path, append=True) as storage:
            await storage.save(record(2))
        with path.open(encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows.count(list(RECORD_FIELDS)), 1)

    def test_unknown_encoding_rejected_early(self) -> None:
        with self.assertRaises(LookupError):
            CSVStorage(self.dir / "x.csv", encoding="no-such-encoding")


# ─────────────────────────── SQLite ───────────────────────────

class TestSQLiteStorage(TempDir):
    async def asyncSetUp(self) -> None:
        self.path = self.dir / "crawler.db"
        self.storage = SQLiteStorage(self.path, batch_size=3)

    async def asyncTearDown(self) -> None:
        await self.storage.close()

    async def test_init_db_creates_tables_and_indexes(self) -> None:
        await self.storage.init_db()
        await self.storage.init_db()  # второй раз — без ошибок
        names = {r["name"] for r in await self.storage.query("SELECT name FROM sqlite_master")}
        self.assertTrue({"pages", "links", "idx_pages_crawled_at", "idx_pages_status", "idx_links_link"} <= names)

    async def test_round_trip(self) -> None:
        originals = [record(i) for i in range(7)]
        await self.storage.save_many(originals)
        await self.storage.flush()
        self.assertEqual(await self.storage.count(), 7)
        self.assertEqual(await self.storage.get(originals[0]["url"]), normalize_record(originals[0]))
        self.assertEqual([p async for p in self.storage.iter_pages(chunk=2)], [normalize_record(r) for r in originals])
        self.assertEqual(self.storage.get_stats()["batches"], 3, "7 записей пачками по 3: 3 + 3 + 1")

    async def test_same_url_updated_not_duplicated(self) -> None:
        await self.storage.save(record(1, title="старый", links=["https://a.ru/"]))
        await self.storage.flush()
        await self.storage.save(record(1, title="новый", links=["https://b.ru/"]))
        await self.storage.flush()
        self.assertEqual(await self.storage.count(), 1)
        self.assertEqual((await self.storage.get(record(1)["url"]))["title"], "новый")
        self.assertEqual(await self.storage.pages_linking_to("https://a.ru/"), [], "старые ссылки заменены")
        self.assertEqual(await self.storage.pages_linking_to("https://b.ru/"), [record(1)["url"]])

    async def test_same_url_twice_in_one_batch(self) -> None:
        await self.storage.save_many([record(1, links=["https://a.ru/"]), record(1, links=["https://b.ru/"])])
        await self.storage.flush()
        self.assertEqual(await self.storage.pages_linking_to("https://a.ru/"), [])

    async def test_concurrent_saves_one_transaction_at_a_time(self) -> None:
        storage = SQLiteStorage(self.dir / "concurrent.db", batch_size=1, retry=RetryStrategy(0))
        async with storage:
            await asyncio.gather(*(storage.save(record(i)) for i in range(30)))
            self.assertEqual(await storage.count(), 30)
        self.assertEqual(storage.get_stats()["failed"], 0)

    async def test_queries(self) -> None:
        await self.storage.save_many([record(1, status_code=200), record(2, status_code=404, title="Не найдено"),
                                      record(3, status_code=200, title="100%_скидка")])
        await self.storage.flush()
        self.assertEqual(await self.storage.status_summary(), {200: 2, 404: 1})
        self.assertEqual([p["url"] for p in await self.storage.find(status_code=404)], [record(2)["url"]])
        self.assertEqual([p["title"] for p in await self.storage.find(title_contains="%_")], ["100%_скидка"],
                         "% и _ в поиске — обычные символы, а не шаблон LIKE")
        self.assertEqual(await self.storage.pages_linking_to("https://site.ru/page/3"), [record(2)["url"]])

    async def test_link_search_uses_index(self) -> None:
        await self.storage.init_db()
        plan = await self.storage.query("EXPLAIN QUERY PLAN SELECT page_url FROM links WHERE link = ?", ("x",))
        self.assertIn("idx_links_link", " ".join(r["detail"] for r in plan))
        plan = await self.storage.query("EXPLAIN QUERY PLAN SELECT url FROM pages WHERE status_code = 200")
        self.assertIn("idx_pages_status", " ".join(r["detail"] for r in plan))

    async def test_batch_is_one_transaction(self) -> None:
        await self.storage.save(record(1))
        await self.storage.flush()
        # Вторая пачка падает на середине: не должно остаться ни одной её записи.
        bad = [record(2), record(3, links=["https://x.ru/", "https://x.ru/"])]
        original = SQLiteStorage._write_batch

        async def failing(self_: SQLiteStorage, records: list) -> None:
            await self_.init_db()
            await self_._db.execute("BEGIN")
            await self_._db.executemany(
                "INSERT INTO pages (url, crawled_at) VALUES (?, ?)", [(r["url"], "x") for r in records])
            await self_._db.execute("ROLLBACK")
            raise sqlite3.IntegrityError("сбой посреди пачки")

        SQLiteStorage._write_batch = failing  # type: ignore[method-assign]
        try:
            await self.storage.save_many(bad)
            await self.storage.flush()
        finally:
            SQLiteStorage._write_batch = original  # type: ignore[method-assign]
        self.assertEqual(await self.storage.count(), 1)
        self.assertEqual(len(self.storage.failed_records), 2)

    async def test_duplicate_links_in_page_are_fine(self) -> None:
        await self.storage.save(record(1, links=["https://x.ru/", "https://x.ru/"]))
        await self.storage.flush()
        self.assertEqual(self.storage.get_stats()["failed"], 0)
        self.assertEqual((await self.storage.get(record(1)["url"]))["links"], ["https://x.ru/", "https://x.ru/"])

    async def test_readable_by_plain_sqlite(self) -> None:
        await self.storage.save(record(1))
        await self.storage.close()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT title FROM pages").fetchone(), ("Страница 1",))


# ─────────────────────────── ошибки записи ───────────────────────────

class FlakyJSON(JSONStorage):
    """Первые fail_times записей пачки обрываются на середине с OSError."""

    def __init__(self, *args: Any, fail_times: int = 2, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fail_times = fail_times
        self.attempts = 0

    async def _write_text(self, text: str) -> None:
        if text == "[" or text.startswith("\n]"):
            return await super()._write_text(text)
        self.attempts += 1
        if self.attempts <= self.fail_times:
            await self._file.write(text[: len(text) // 2])  # половина пачки уже на диске…
            await self._file.flush()
            raise OSError(28, "No space left on device")   # …и тут место кончилось
        await super()._write_text(text)


class TestWriteErrors(TempDir):
    def retry(self, max_retries: int = 3) -> RetryStrategy:
        return RetryStrategy(max_retries, base_delay=0.01, retry_on=[OSError])

    async def test_write_retried_and_partial_write_rolled_back(self) -> None:
        path = self.dir / "out.jsonl"
        with self.assertLogs("crawler.retry", level="WARNING"):
            async with FlakyJSON(path, batch_size=3, retry=self.retry()) as storage:
                await storage.save_many(record(i) for i in range(3))
        self.assertEqual(storage.attempts, 3)
        restored = [r async for r in JSONStorage.read(path)]
        self.assertEqual([r["url"] for r in restored], [record(i)["url"] for i in range(3)],
                         "ни мусора от оборванных попыток, ни дублей")
        self.assertEqual(storage.get_stats()["write_retries"], 2)

    async def test_partial_write_in_array_mode_rolled_back(self) -> None:
        path = self.dir / "out.json"
        async with FlakyJSON(path, lines=False, batch_size=2, retry=self.retry(), fail_times=1) as storage:
            await storage.save_many(record(i) for i in range(4))
        self.assertEqual(len(json.loads(path.read_text())), 4)

    async def test_permanent_failure_logged_and_not_raised(self) -> None:
        directory = self.dir / "i_am_a_directory"
        directory.mkdir()
        storage = JSONStorage(directory, batch_size=2, retry=self.retry(max_retries=1))
        with self.assertLogs("crawler.storage", level="ERROR") as logs:
            await storage.save_many([record(1), record(2), record(3)])
            await storage.close()
        self.assertIn("не удалось сохранить 2 записей", "\n".join(logs.output))
        stats = storage.get_stats()
        self.assertEqual((stats["saved"], stats["failed"]), (0, 3))
        self.assertEqual(len(storage.failed_records), 3, "несохранённое не потеряно — лежит в памяти")

    async def test_invalid_record_rejected_immediately(self) -> None:
        async with JSONStorage(self.dir / "x.jsonl") as storage:
            with self.assertRaises(ValueError):
                await storage.save({"title": "без url"})

    async def test_multi_storage_isolates_failures(self) -> None:
        directory = self.dir / "dir.jsonl"
        directory.mkdir()
        broken = JSONStorage(directory, retry=self.retry(0))
        good = JSONStorage(self.dir / "good.jsonl")
        with self.assertLogs("crawler.storage", level="ERROR"):
            async with MultiStorage(broken, good) as storage:
                await storage.save(record(1))
        self.assertEqual(len([r async for r in JSONStorage.read(self.dir / "good.jsonl")]), 1)


# ─────────────────────────── интеграция с краулером ───────────────────────────

PAGES = {"/": ["/a", "/b"], "/a": ["/c"], "/b": [], "/c": []}


class TestCrawlerStorage(TempDir):
    async def asyncSetUp(self) -> None:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.page)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def asyncTearDown(self) -> None:
        await self._runner.cleanup()

    async def page(self, request: web.Request) -> web.Response:
        links = PAGES.get(request.path)
        if links is None:
            raise web.HTTPNotFound()
        body = "".join(f'<a href="{link}">{link}</a>' for link in links)
        return web.Response(content_type="text/html",
                            text=f'<title>Стр {request.path}</title><meta name="description" content="d">{body}')

    async def test_every_page_saved_and_closed_with_crawler(self) -> None:
        path = self.dir / "results.jsonl"
        crawler = AsyncCrawler(max_depth=3, storage=JSONStorage(path, batch_size=2))
        started = datetime.now(UTC)
        results = await crawler.crawl([self.base + "/"])
        await crawler.close()
        self.assertTrue(crawler.storage.closed)
        saved = {r["url"]: r async for r in JSONStorage.read(path)}
        self.assertEqual(set(saved), set(results))
        page = saved[self.base + "/a"]
        self.assertEqual((page["title"], page["status_code"], page["content_type"]),
                         ("Стр /a", 200, "text/html"))
        self.assertEqual(page["links"], [self.base + "/c"])
        self.assertEqual(page["metadata"]["description"], "d")
        self.assertLess(abs(page["crawled_at"] - started), timedelta(seconds=10))

    async def test_spec_example_with_sqlite(self) -> None:
        db_storage = SQLiteStorage(self.dir / "crawler.db")
        crawler = AsyncCrawler(storage=db_storage, max_depth=3)
        await crawler.crawl(start_urls=[self.base + "/"])
        await crawler.close()
        async with SQLiteStorage(self.dir / "crawler.db") as reader:
            self.assertEqual(await reader.count(), 4)
            self.assertEqual(await reader.pages_linking_to(self.base + "/c"), [self.base + "/a"])

    async def test_buffer_flushed_at_end_of_crawl(self) -> None:
        storage = SQLiteStorage(self.dir / "crawler.db", batch_size=1000)
        async with AsyncCrawler(storage=storage, max_depth=3) as crawler:
            await crawler.crawl([self.base + "/"])
            self.assertEqual(await storage.count(), 4, "после crawl() всё уже на диске, до close()")
            self.assertEqual(crawler.get_stats()["storage"]["saved"], 4)

    async def test_crawl_continues_when_storage_broken(self) -> None:
        directory = self.dir / "dir.jsonl"
        directory.mkdir()
        storage = JSONStorage(directory, batch_size=1, retry=RetryStrategy(1, base_delay=0.01, retry_on=[OSError]))
        with self.assertLogs("crawler.storage", level="ERROR"):
            async with AsyncCrawler(storage=storage, max_depth=3) as crawler:
                results = await crawler.crawl([self.base + "/"])
        self.assertEqual(len(results), 4, "обход не упал из-за диска")
        self.assertEqual(crawler.get_stats()["storage"]["failed"], 4)

    async def test_crawl_continues_when_storage_raises(self) -> None:
        class Exploding(JSONStorage):
            async def save(self, data: Any) -> None:
                raise RuntimeError("баг в хранилище")

        async with AsyncCrawler(storage=Exploding(self.dir / "x.jsonl"), max_depth=3) as crawler:
            results = await crawler.crawl([self.base + "/"])
        self.assertEqual(len(results), 4)
        self.assertEqual(crawler.get_stats()["storage"]["crawler_errors"], 4)

    async def test_multi_storage_from_crawler(self) -> None:
        storage = MultiStorage(JSONStorage(self.dir / "r.jsonl"), CSVStorage(self.dir / "r.csv"),
                               SQLiteStorage(self.dir / "r.db"))
        async with AsyncCrawler(storage=storage, max_depth=3) as crawler:
            await crawler.crawl([self.base + "/"])
        self.assertEqual(len([r async for r in JSONStorage.read(self.dir / "r.jsonl")]), 4)
        self.assertEqual(len(await CSVStorage.read(self.dir / "r.csv")), 4)
        async with SQLiteStorage(self.dir / "r.db") as db:
            self.assertEqual(await db.count(), 4)

    async def test_failed_pages_not_saved(self) -> None:
        PAGES["/"].append("/missing")
        try:
            async with AsyncCrawler(storage=JSONStorage(self.dir / "r.jsonl"), max_depth=3) as crawler:
                await crawler.crawl([self.base + "/"])
        finally:
            PAGES["/"].remove("/missing")
        urls = {r["url"] async for r in JSONStorage.read(self.dir / "r.jsonl")}
        self.assertNotIn(self.base + "/missing", urls)
        self.assertIn(self.base + "/missing", crawler.failed_urls)


if __name__ == "__main__":
    unittest.main()
