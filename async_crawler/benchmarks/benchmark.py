from __future__ import annotations

import argparse
import asyncio
import cProfile
import json
import pstats
import resource
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PY = sys.executable
FILLER = "<p>" + "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 40 + "</p>"  # ~2.3 КБ текста


class TestSite:
    def __init__(self, pages: int, latency: float) -> None:
        self.pages, self.latency = pages, latency
        self.base = ""
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None

    def __enter__(self) -> TestSite:
        threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True).start()
        self._ready.wait(10)
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._loop and self._stop
        self._loop.call_soon_threadsafe(self._stop.set)

    async def _serve(self) -> None:
        from aiohttp import web

        async def page(request: web.Request) -> web.Response:
            i = int(request.match_info["i"])
            if i >= self.pages:
                raise web.HTTPNotFound()
            await asyncio.sleep(self.latency)
            links = "".join(f'<a href="/p/{j}">стр {j}</a>' for j in (2 * i + 1, 2 * i + 2, 0) if j < self.pages)
            return web.Response(content_type="text/html",
                                text=f"<html><head><title>Стр {i}</title></head><body><h1>{i}</h1>{FILLER}{links}</body></html>")

        app = web.Application()
        app.router.add_get("/p/{i}", page)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, backlog=1024)
        await site.start()
        self.base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        self._ready.set()
        await self._stop.wait()
        await runner.cleanup()


def crawl_sync(start: str, max_pages: int) -> int:
    import requests
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin

    seen, queue, done = {start}, deque([start]), 0
    with requests.Session() as session:
        while queue and done < max_pages:
            url = queue.popleft()
            response = session.get(url, timeout=10)
            done += 1
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, "lxml")
            for a in soup.find_all("a", href=True):
                link = urljoin(url, a["href"])
                if link not in seen:
                    seen.add(link)
                    queue.append(link)
    return done


async def crawl_async(start: str, max_pages: int, concurrency: int) -> int:
    from crawler import AsyncCrawler

    async with AsyncCrawler(max_concurrent=concurrency, max_depth=10_000, total_timeout=60) as crawler:
        results = await crawler.crawl([start], max_pages=max_pages, on_progress=lambda s: None)
    return len(results)


def max_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / 1024 / 1024 if sys.platform == "darwin" else rss / 1024  # macOS — байты, Linux — КБ


def measure(kind: str, pages: int, latency: float, concurrency: int) -> dict:
    import aiohttp, bs4, requests  # noqa: F401, E401 — загрузить заранее, чтобы не считать импорты
    import crawler  # noqa: F401
    with TestSite(pages, latency) as site:
        start = f"{site.base}/p/0"
        before = max_rss_mb()
        started = time.perf_counter()
        if kind == "sync":
            done = crawl_sync(start, pages)
        else:
            done = asyncio.run(crawl_async(start, pages, concurrency))
        elapsed = time.perf_counter() - started
    return {"kind": kind, "pages": done, "seconds": round(elapsed, 3), "pages_per_sec": round(done / elapsed, 1),
            "rss_mb": round(max_rss_mb(), 1), "rss_growth_mb": round(max_rss_mb() - before, 1),
            "concurrency": concurrency if kind == "async" else 1}


def run_isolated(kind: str, pages: int, latency: float, concurrency: int) -> dict:
    out = subprocess.run([PY, __file__, "--one", kind, "--pages", str(pages), "--latency", str(latency),
                          "--concurrency", str(concurrency)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def profile(pages: int, latency: float, concurrency: int) -> None:
    with TestSite(pages, latency) as site:
        profiler = cProfile.Profile()
        profiler.enable()
        asyncio.run(crawl_async(f"{site.base}/p/0", pages, concurrency))
        profiler.disable()
    stats = pstats.Stats(profiler)
    stats.sort_stats("tottime").print_stats(15)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--one", choices=("sync", "async"))
    parser.add_argument("--pages", type=int, default=100)
    parser.add_argument("--latency", type=float, default=0.02)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--output", default=str(ROOT / "results" / "benchmark.json"))
    args = parser.parse_args()

    if args.one:
        print(json.dumps(measure(args.one, args.pages, args.latency, args.concurrency)))
        return
    if args.profile:
        profile(args.pages, args.latency, args.concurrency)
        return

    print(f"Задержка ответа сервера: {args.latency * 1000:.0f} мс, async — {args.concurrency} одновременных запросов\n")
    rows = []
    plan = [("sync", 100, 1), ("async", 100, args.concurrency), ("sync", 500, 1), ("async", 500, args.concurrency),
            ("async", 1000, args.concurrency), ("async", 1000, 50)]
    print(f"{'тип':<6} {'потоков':>7} {'страниц':>8} {'время':>8} {'скорость':>12} {'RSS':>9} {'рост RSS':>9}")
    for kind, pages, concurrency in plan:
        row = run_isolated(kind, pages, args.latency, concurrency)
        rows.append(row)
        print(f"{kind:<6} {row['concurrency']:>7} {row['pages']:>8} {row['seconds']:>7.2f}с "
              f"{row['pages_per_sec']:>7.1f} стр/с {row['rss_mb']:>6.1f} МБ {row['rss_growth_mb']:>6.1f} МБ", flush=True)

    by = {(r["kind"], r["pages"]): r for r in rows if r["kind"] == "sync" or r["concurrency"] == args.concurrency}
    print()
    for pages in (100, 500):
        print(f"{pages} страниц: async быстрее sync в {by[('sync', pages)]['seconds'] / by[('async', pages)]['seconds']:.1f} раза")
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps({"latency": args.latency, "concurrency": args.concurrency, "runs": rows},
                                            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nРезультаты: {args.output}")


if __name__ == "__main__":
    main()
