"""Демо дня 6: обход сайта с сохранением в JSON Lines, JSON, CSV и SQLite, статистика и чтение данных.

Запуск: /Users/igor/anaconda3/bin/python3 demo_storage.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

from crawler import AsyncCrawler, CSVStorage, JSONStorage, MultiStorage, SQLiteStorage, format_progress

START_URL = "https://books.toscrape.com/"
OUT = Path(__file__).parent / "results" / "day6"


def show_progress(stats: dict[str, Any]) -> None:
    line = format_progress(stats)
    if sys.stdout.isatty():
        print("\r" + line, end="\n" if stats["finished"] else "", flush=True)
    else:
        print(line, flush=True)


async def crawl() -> AsyncCrawler:
    print("═" * 100)
    print(f"1. ОБХОД {START_URL} С СОХРАНЕНИЕМ В 4 ФОРМАТА")
    print("═" * 100)
    (OUT / "crawler.db").unlink(missing_ok=True)
    storage = MultiStorage(
        JSONStorage(OUT / "pages.jsonl", batch_size=10),                  # построчно — для больших объёмов
        JSONStorage(OUT / "pages.json", lines=False, batch_size=10),      # массив с отступами — для глаз
        CSVStorage(OUT / "pages.csv", encoding="utf-8-sig", batch_size=10),  # BOM — Excel поймёт кириллицу
        SQLiteStorage(OUT / "crawler.db", batch_size=20),
    )
    crawler = AsyncCrawler(max_concurrent=5, max_depth=2, max_per_domain=3, storage=storage)
    results = await crawler.crawl([START_URL], max_pages=40, on_progress=show_progress, progress_interval=1)
    stats = crawler.get_stats()
    await crawler.close()

    print(f"\nОбработано {len(results)} страниц за {stats['elapsed']:.1f} с\n")
    print(f"{'хранилище':<32} {'записей':>8} {'пачек':>6} {'ср. пачка':>10} {'размер':>10} {'повторов':>9} {'ошибок':>7}")
    print("─" * 88)
    for s in storage.get_stats()["storages"]:
        print(f"{s['storage']:<32} {s['saved']:>8} {s['batches']:>6} {s['avg_batch_time'] * 1000:>8.1f}мс "
              f"{s['file_size'] / 1024:>8.1f}КБ {s['write_retries']:>9} {s['failed']:>7}")
    return crawler


async def read_back() -> None:
    print("\n" + "═" * 100)
    print("2. ЧИТАЕМ СОХРАНЁННОЕ")
    print("═" * 100)

    first = None
    count = 0
    async for record in JSONStorage.read(OUT / "pages.jsonl"):
        first = first or record
        count += 1
    assert first is not None
    print(f"JSON Lines: {count} записей, читаются по одной. Первая:")
    print(f"  {first['url']}\n  «{first['title']}», {first['status_code']}, {first['content_type']}, "
          f"ссылок {len(first['links'])}, crawled_at={first['crawled_at']:%Y-%m-%d %H:%M:%S %Z}")

    array = [r async for r in JSONStorage.read(OUT / "pages.json")]
    print(f"JSON-массив: {len(array)} записей")

    rows = await CSVStorage.read(OUT / "pages.csv", encoding="utf-8-sig")
    print(f"CSV: {len(rows)} строк, links восстановлен из JSON-ячейки: {type(rows[0]['links']).__name__} "
          f"из {len(rows[0]['links'])}")

    async with SQLiteStorage(OUT / "crawler.db") as db:
        print(f"\nSQLite: {await db.count()} страниц, статусы {await db.status_summary()}")

        print("Поиск по заголовку «Travel»:")
        for page in await db.find(title_contains="Travel", limit=3):
            print(f"  {page['title']}  ←  {page['url']}")

        print("Самые популярные цели ссылок (индекс idx_links_link):")
        top = await db.query("SELECT link, COUNT(*) AS n FROM links GROUP BY link ORDER BY n DESC LIMIT 5")
        for row in top:
            print(f"  {row['n']:>3} страниц ссылаются на {row['link']}")

        target = top[-1]["link"]
        linking = await db.pages_linking_to(target)
        print(f"Кто ссылается на {target}: {len(linking)} стр., например {linking[0]}")

        plan = await db.query("EXPLAIN QUERY PLAN SELECT page_url FROM links WHERE link = ?", (target,))
        print(f"План запроса: {plan[0]['detail']}")


async def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    await crawl()
    await read_back()
    print(f"\n💾 Файлы: {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
