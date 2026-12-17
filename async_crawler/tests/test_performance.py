"""Быстрые проверки производительности (полный замер — benchmarks/benchmark.py)."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmarks"))

from benchmark import TestSite, crawl_async, crawl_sync  # noqa: E402

logging.getLogger("crawler").propagate = False


class TestPerformance(unittest.TestCase):
    def timed(self, func, *args) -> tuple[int, float]:
        started = time.perf_counter()
        result = func(*args)
        return result, time.perf_counter() - started

    def test_async_much_faster_than_sync(self) -> None:
        with TestSite(pages=60, latency=0.02) as site:
            start = f"{site.base}/p/0"
            sync_pages, sync_time = self.timed(crawl_sync, start, 60)
            async_pages, async_time = self.timed(lambda: asyncio.run(crawl_async(start, 60, 20)))
        self.assertEqual((sync_pages, async_pages), (60, 60))
        self.assertGreater(sync_time / async_time, 4, f"sync {sync_time:.2f} с, async {async_time:.2f} с")

    def test_scales_to_1000_pages(self) -> None:
        with TestSite(pages=1000, latency=0.005) as site:
            pages, elapsed = self.timed(lambda: asyncio.run(crawl_async(f"{site.base}/p/0", 1000, 50)))
        self.assertEqual(pages, 1000)
        self.assertLess(elapsed, 10)


if __name__ == "__main__":
    unittest.main()
