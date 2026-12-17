"""Демо дня 7: AdvancedCrawler из конфига, sitemap как источник URL, статистика и HTML-отчёт.

Запуск: /Users/igor/anaconda3/bin/python3 demo_advanced.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from crawler import AdvancedCrawler, CrawlerConfig

HERE = Path(__file__).parent
OUT = HERE / "results" / "day7"


async def from_config() -> None:
    print("═" * 100)
    print("1. AdvancedCrawler.from_config('config.yaml') — books.toscrape.com")
    print("═" * 100)
    crawler = AdvancedCrawler.from_config(HERE / "config.yaml")

    await crawler.crawl()

    stats = crawler.get_stats()
    print(f"Обработано: {stats['total_pages']} страниц")
    print(f"Успешно: {stats['successful']}")
    print(f"Ошибок: {stats['failed']}")
    print(f"Скорость: {stats['pages_per_sec']:.1f} стр/с, время {stats['elapsed']:.1f} с, "
          f"ответ в среднем {stats['avg_response_time'] * 1000:.0f} мс")
    print(f"Статусы: {stats['status_codes']}, домены: {stats['top_domains']}")

    report = crawler.export_to_html_report(OUT / "report.html")
    crawler.export_to_json(OUT / "stats.json")
    await crawler.close()
    print(f"📄 {report}")


async def from_sitemap() -> None:
    print("\n" + "═" * 100)
    print("2. SITEMAP КАК ИСТОЧНИК URL — docs.python.org (адрес sitemap берётся из robots.txt)")
    print("═" * 100)
    config = CrawlerConfig.from_dict({
        "start": {"urls": ["https://docs.python.org/3/"], "discover_sitemaps": True},
        "limits": {"max_pages": 15, "max_depth": 0},   # только стартовая страница и адреса из sitemap
        "http": {"user_agent": "StudyCrawler/1.0 (+educational project)"},
        "politeness": {"respect_robots": True, "rate_limit": 3},
        "logging": {"console_level": "ERROR"},
        "progress": {"enabled": False},
    })
    async with AdvancedCrawler(config) as crawler:
        results = await crawler.crawl()
        stats = crawler.get_stats()
        print(f"Sitemap прочитаны: {crawler.sitemap.sitemaps_read}")
        print(f"URL в sitemap: {len(crawler.sitemap_urls)}, например:")
        for url in crawler.sitemap_urls[:5]:
            print(f"  {url}")
        print(f"Обойдено {stats['total_pages']} (лимит max_pages=15), успешно {stats['successful']}, "
              f"заблокировано robots.txt {stats['blocked']}")
        for url, page in list(results.items())[:5]:
            print(f"  [{page['status']}] {page['title']}")
        crawler.export_to_html_report(OUT / "sitemap_report.html")


async def main() -> None:
    await from_config()
    await from_sitemap()
    print(f"\nФайлы: {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
