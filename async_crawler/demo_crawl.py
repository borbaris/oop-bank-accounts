from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from crawler import AsyncCrawler, format_progress

START_URLS = ["https://books.toscrape.com/", "https://quotes.toscrape.com/"]
RESULTS_DIR = Path(__file__).parent / "results"


def show_progress(stats: dict[str, Any]) -> None:
    line = format_progress(stats)
    if sys.stdout.isatty():
        print("\r" + line, end="\n" if stats["finished"] else "", flush=True)
    else:
        print(line, flush=True)


def save(crawler: AsyncCrawler, stats: dict[str, Any]) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"crawl_{datetime.now():%Y%m%d_%H%M%S}.json"
    data = {
        "start_urls": START_URLS,
        "stats": stats,
        "pages": crawler.processed_urls,
        "failed": crawler.failed_urls,
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def main() -> None:
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")

    async with AsyncCrawler(max_concurrent=10, max_depth=2, max_per_domain=3,
                            read_timeout=10, total_timeout=20) as crawler:
        results = await crawler.crawl(
            start_urls=START_URLS,
            max_pages=60,
            same_domain_only=True,
            exclude_patterns=[r"/login", r"/tag/"],
            on_progress=show_progress,
            progress_interval=0.5,
        )
    stats = crawler.get_stats()

    print(f"\nОбработано: {len(results)} страниц, ошибок {len(crawler.failed_urls)}, "
          f"в очереди осталось {stats['queued']} (лимит max_pages={stats['limit']})")
    print(f"Время {stats['elapsed']:.1f} с, скорость {stats['pages_per_sec']:.1f} стр/с")
    concurrency = stats["concurrency"]
    print(f"Пик одновременных запросов: всего {concurrency['peak_active']} (лимит {concurrency['max_concurrent']}), "
          f"по доменам {concurrency['peak_by_domain']} (лимит {concurrency['max_per_domain']})")
    print(f"Пропущено ссылок: {stats['skipped']}")

    by_depth: dict[int, int] = {}
    for page in results.values():
        by_depth[page["depth"]] = by_depth.get(page["depth"], 0) + 1
    print("Страниц по глубине:", dict(sorted(by_depth.items())))

    print("\nПервые 10 страниц:")
    for url, page in list(results.items())[:10]:
        print(f"  [{page['depth']}] {url[:70]:<70} {(page['title'] or '—')[:40]}")
    for url, error in crawler.failed_urls.items():
        print(f"  ❌ {url}: {error}")

    print(f"\n💾 Сохранено: {save(crawler, stats)}")


if __name__ == "__main__":
    asyncio.run(main())
