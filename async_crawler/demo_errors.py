"""Демо дня 5: разные типы ошибок, автоматические повторы, circuit breaker и отчёт об ошибках.

Запуск: /Users/igor/anaconda3/bin/python3 demo_errors.py
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

from crawler import AsyncCrawler, CircuitBreaker, FetchResult, RetryStrategy

RESULTS_DIR = Path(__file__).parent / "results"

URLS = {
    "https://example.com/": "всё хорошо",
    "https://httpbin.org/status/200,503": "случайно 200 или 503 — повтор лечит",
    "https://httpbin.org/delay/3": "ответ через 3 с при read_timeout 2 с — таймаут растёт",
    "https://httpbin.org/status/503": "503 всегда — повторы и отказ",
    "https://httpbin.org/status/500": "500 — повтор только один",
    "https://httpbin.org/status/429": "429 — пауза в 4 раза длиннее",
    "https://httpbin.org/status/404": "404 — без повторов",
    "https://httpbin.org/status/403": "403 — без повторов",
    "http://127.0.0.1:9/": "connection refused — сетевая ошибка",
    "https://no-such-site-for-crawler.invalid/": "DNS — сетевая ошибка",
}


def outcome(result: FetchResult) -> str:
    if result.ok:
        return f"✅ {result.status}"
    assert result.error is not None
    return f"❌ {type(result.error).__name__}"


async def error_types() -> AsyncCrawler:
    print("═" * 110)
    print("1. РАЗНЫЕ ОШИБКИ И ПОВТОРЫ (max_retries=3, base_delay=0.5 с, backoff ×2, таймаут ×2 на повторе)")
    print("═" * 110)
    strategy = RetryStrategy(max_retries=3, backoff_factor=2.0, base_delay=0.5, timeout_factor=2.0)
    async with AsyncCrawler(max_concurrent=10, connect_timeout=3, read_timeout=2, total_timeout=20,
                            retry_strategy=strategy) as crawler:
        results = await crawler.fetch_all(list(URLS))

    print(f"\n{'URL':<45} {'итог':<24} {'попыток':>7} {'время':>7}  что проверяем")
    print("─" * 110)
    for result in results:
        print(f"{result.url[:45]:<45} {outcome(result):<24} {result.attempts:>7} {result.elapsed:>6.2f}с  "
              f"{URLS[result.url]}")
    return crawler


async def circuit_breaker() -> AsyncCrawler:
    print("\n" + "═" * 110)
    print("2. CIRCUIT BREAKER: 8 запросов подряд к сломанному эндпоинту")
    print("═" * 110)
    breaker = CircuitBreaker(failure_threshold=0.5, min_requests=3, recovery_time=3)
    async with AsyncCrawler(retry_strategy=RetryStrategy(max_retries=0), circuit_breaker=breaker) as crawler:
        for i in range(1, 9):
            result = await crawler.fetch("https://httpbin.org/status/503")
            print(f"  запрос {i}: {outcome(result):<24} {result.elapsed:5.2f} с   "
                  f"breaker: {breaker.state('httpbin.org').value}")
        print("  … ждём 3 с (recovery_time)")
        await asyncio.sleep(3.1)
        result = await crawler.fetch("https://httpbin.org/status/200")
        print(f"  пробный запрос: {outcome(result)}   breaker: {breaker.state('httpbin.org').value}")
    return crawler


def print_report(crawler: AsyncCrawler) -> None:
    report = crawler.error_report()
    print("\n" + "═" * 110)
    print("3. СТАТИСТИКА ОШИБОК (часть 1)")
    print("═" * 110)
    print("Ошибки по типам (каждая попытка):")
    for name, count in sorted(report["errors_by_type"].items(), key=lambda item: -item[1]):
        print(f"  {name:<22} {count}")
    print(f"Попыток всего: {report['attempts']}, из них повторов: {report['retries']}")
    print(f"Успешных повторов (запрос удался только благодаря повтору): {report['recovered_by_retry']}")
    print(f"Среднее время на повтор (пауза + запрос): {report['avg_retry_time']:.2f} с")
    print("Постоянные ошибки:")
    for url, message in report["permanent_errors"].items():
        print(f"  🚫 {url} — {message}")
    print("Сдались после повторов:")
    for url, message in report["gave_up"].items():
        print(f"  ❌ {url} — {message}")


def save(report: dict, breaker_report: dict) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"errors_{datetime.now():%Y%m%d_%H%M%S}.json"
    data = {"retries_demo": report, "circuit_breaker_demo": breaker_report}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s.%(msecs)03d %(name)-14s %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("crawler").setLevel(logging.ERROR)
    logging.getLogger("crawler.retry").setLevel(logging.INFO)    # каждая попытка: тип, URL, номер, пауза
    logging.getLogger("crawler.circuit").setLevel(logging.INFO)

    first = await error_types()
    second = await circuit_breaker()
    print_report(first)
    print(f"\n💾 Отчёт: {save(first.error_report(), second.error_report())}")


if __name__ == "__main__":
    asyncio.run(main())
