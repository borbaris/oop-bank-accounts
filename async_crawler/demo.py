"""Демо дня 1: качаем реальные сайты параллельно и сравниваем с последовательной загрузкой.

Запуск: .venv/bin/python demo.py
"""

from __future__ import annotations

import asyncio
import logging
import time

from crawler import AsyncCrawler, FetchResult

URLS = [
    "https://example.com",
    "https://www.python.org",
    "https://docs.aiohttp.org/en/stable/",
    "https://httpbin.org/delay/1",            # сервер отвечает через 1 с
    "https://httpbin.org/delay/2",            # через 2 с
    "https://httpbin.org/status/404",         # страницы нет
    "https://httpbin.org/status/500",         # сервер сломан
    "https://httpbin.org/delay/10",           # дольше read_timeout будет таймаут
    "https://no-such-site-for-crawler.invalid",  # домен не существует
    "ftp://example.com/file.txt",             # не http(s)
]

CRAWLER_OPTIONS = {"connect_timeout": 5, "read_timeout": 4, "total_timeout": 15}


def print_table(results: list[FetchResult]) -> None:
    print(f"\n{'URL':<45} {'итог':<14} {'код':>4} {'время':>7}  подробности")
    print("─" * 106)
    for r in results:
        status = str(r.status) if r.status is not None else "—"
        if r.ok:
            outcome, details = "✅ ok", f"{len(r.content or ''):,} символов".replace(",", " ")
        else:
            assert r.error is not None
            outcome, details = "❌ " + r.error.kind.value, r.error.message
        print(f"{r.url[:45]:<45} {outcome:<14} {status:>4} {r.elapsed:>6.2f}с  {details[:60]}")


async def timed_run(max_concurrent: int) -> tuple[list[FetchResult], float]:
    async with AsyncCrawler(max_concurrent=max_concurrent, **CRAWLER_OPTIONS) as crawler:
        started = time.perf_counter()
        results = await crawler.fetch_all(URLS)
        return results, time.perf_counter() - started


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")

    print("═" * 100)
    print(f"ПАРАЛЛЕЛЬНО: {len(URLS)} URL, max_concurrent=10")
    print("═" * 100)
    parallel_results, parallel_time = await timed_run(max_concurrent=10)
    print_table(parallel_results)
    ok = sum(r.ok for r in parallel_results)
    print(f"\nУспешно {ok} из {len(parallel_results)}, общее время {parallel_time:.2f} с")
    print(f"Сумма времени всех запросов: {sum(r.elapsed for r in parallel_results):.2f} с "
          f"— столько заняла бы загрузка по очереди")

    print("\n" + "═" * 100)
    print("ПОСЛЕДОВАТЕЛЬНО: те же URL, max_concurrent=1 (подробный лог отключён)")
    print("═" * 100)
    logging.getLogger("crawler").setLevel(logging.ERROR)
    _, sequential_time = await timed_run(max_concurrent=1)

    print(f"\nПоследовательно: {sequential_time:6.2f} с")
    print(f"Параллельно:     {parallel_time:6.2f} с")
    print(f"Ускорение:       ×{sequential_time / parallel_time:.1f}")
    print("Параллельно общее время ≈ самый долгий запрос, по очереди — сумма всех.")


if __name__ == "__main__":
    asyncio.run(main())
