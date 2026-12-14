"""Демо дня 4: вежливый обход docs.python.org — robots.txt, rate limiting, статистика задержек.

Запуск: /Users/igor/anaconda3/bin/python3 demo_polite.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

from crawler import AsyncCrawler, RetryStrategy, RobotsParser, format_progress

USER_AGENT = "MyBot/1.0 (study project)"
START_URL = "https://docs.python.org/3/"

CHECKS = [
    ("https://docs.python.org/3/library/asyncio.html", USER_AGENT),
    ("https://docs.python.org/2.7/", USER_AGENT),
    ("https://docs.python.org/dev/whatsnew/", USER_AGENT),
    ("https://www.python.org/downloads/", USER_AGENT),
    ("https://www.python.org/webstats/", USER_AGENT),
    ("https://www.python.org/downloads/", "Nutch"),
]


def show_progress(stats: dict[str, Any]) -> None:
    line = format_progress(stats)
    if sys.stdout.isatty():
        print("\r" + line, end="\n" if stats["finished"] else "", flush=True)
    else:
        print(line, flush=True)


async def show_robots_rules() -> None:
    print("═" * 100)
    print("1. ПРАВИЛА robots.txt")
    print("═" * 100)
    robots = RobotsParser(user_agent=USER_AGENT)
    for site in ("https://docs.python.org/", "https://www.python.org/"):
        data = await robots.fetch_robots(site)
        print(f"{data['robots_url']}: HTTP {data['status']}, групп {len(data['groups'])}")
    print()
    for url, agent in CHECKS:
        verdict = "✅ можно" if robots.can_fetch(url, agent) else "🚫 нельзя"
        print(f"  {verdict:<9} {agent.split('/')[0]:<7} {url}")


async def polite_crawl() -> None:
    print("\n" + "═" * 100)
    print(f"2. ОБХОД {START_URL}: 2 req/s, min_delay 0.5 с, jitter 0.2 с, robots.txt")
    print("═" * 100)
    crawler = AsyncCrawler(
        max_concurrent=5,
        max_depth=1,
        requests_per_second=2.0,
        respect_robots=True,
        min_delay=0.5,
        jitter=0.2,
        retry_strategy=RetryStrategy(max_retries=2),
        user_agent=USER_AGENT,
    )
    async with crawler:
        results = await crawler.crawl([START_URL], max_pages=15, on_progress=show_progress,
                                      progress_interval=1.0)
    stats = crawler.get_stats()
    rate = stats["rate"]

    print(f"\nОбработано {len(results)} страниц, ошибок {len(crawler.failed_urls)}, "
          f"заблокировано robots.txt {len(crawler.blocked_urls)}")
    print("\nЗАДЕРЖКИ")
    print(f"  запросов всего:              {rate['requests']} (включая robots.txt)")
    print(f"  заданный интервал:           {rate['base_interval']:.2f} с + jitter до 0.2 с")
    print(f"  средняя пауза между запросами: {rate['avg_delay']:.2f} с")
    print(f"  среднее ожидание разрешения: {rate['avg_wait']:.2f} с")
    print(f"  средняя скорость:            {rate['requests'] / stats['elapsed']:.2f} req/s за {stats['elapsed']:.1f} с")

    print("\nЗАБЛОКИРОВАНО robots.txt (не запрашивались):")
    for url, reason in list(crawler.blocked_urls.items())[:10]:
        print(f"  🚫 {url}  — {reason}")
    if len(crawler.blocked_urls) > 10:
        print(f"  … и ещё {len(crawler.blocked_urls) - 10}")


async def main() -> None:
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    await show_robots_rules()
    await polite_crawl()


if __name__ == "__main__":
    asyncio.run(main())
