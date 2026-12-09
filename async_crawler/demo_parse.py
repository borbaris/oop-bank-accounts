"""Демо дня 2: качаем и разбираем несколько реальных страниц.

Запуск: /Users/igor/anaconda3/bin/python3 demo_parse.py
"""

from __future__ import annotations

import asyncio
import logging
from pprint import pformat
from typing import Any

from crawler import AsyncCrawler

URLS = [
    "https://example.com",
    "http://python.org",
    "https://docs.python.org/3/library/asyncio.html",
    "https://en.wikipedia.org/wiki/HTML",
    "https://httpbin.org/json",
    "https://httpbin.org/status/404",
]


def summary(page: dict[str, Any]) -> dict[str, Any]:
    return {
        "url": page["url"],
        "final_url": page.get("final_url"),
        "title": page["title"],
        "text_length": len(page["text"]),
        "links_count": len(page["links"]),
        "links": page["links"][:3] + (["..."] if len(page["links"]) > 3 else []),
        "images_count": len(page["images"]),
        "headings": [f"h{h['level']} {h['text']}" for h in page["headings"][:4]],
        "metadata": page["metadata"],
        "warnings": page["warnings"],
        "error": page["error"],
    }


def print_stats(pages: list[dict[str, Any]]) -> None:
    columns = ("текст", "ссылок", "картинок", "заголов.", "таблиц", "списков")
    print(f"\n{'страница':<48}" + "".join(f"{c:>10}" for c in columns))
    print("─" * (48 + 10 * len(columns)))
    for p in pages:
        name = p["url"].removeprefix("https://").removeprefix("http://")[:46]
        if p["error"]:
            print(f"{name:<48}  ❌ {p['error']['kind']}: {p['error']['message']}")
            continue
        values = (len(p["text"]), len(p["links"]), len(p["images"]),
                  len(p["headings"]), len(p["tables"]), len(p["lists"]))
        print(f"{name:<48}" + "".join(f"{v:>10,}".replace(",", " ") for v in values))


async def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    async with AsyncCrawler(max_concurrent=5, read_timeout=10, total_timeout=20) as crawler:
        pages = await asyncio.gather(*(crawler.fetch_and_parse(url) for url in URLS))

    for page in pages:
        print("\n" + "═" * 100)
        print(pformat(summary(page), width=100, sort_dicts=False))

    print("\n" + "═" * 100)
    print("СТАТИСТИКА")
    print_stats(pages)

    wiki = next((p for p in pages if "wikipedia" in p["url"] and not p["error"]), None)
    table = next((t for t in wiki["tables"] if t["headers"]), None) if wiki else None
    if table:
        print(f"\nТаблица из Википедии: заголовки {table['headers'][:4]}, строк {len(table['rows'])}")
        for row in table["rows"][:3]:
            print("   ", [cell[:30] for cell in row[:3]])


if __name__ == "__main__":
    asyncio.run(main())
