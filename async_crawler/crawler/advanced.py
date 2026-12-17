"""AdvancedCrawler — всё вместе: конфиг, логирование, sitemap, вежливость, повторы, хранилища, статистика, отчёты."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import TracebackType
from typing import Any

from .circuit_breaker import CircuitBreaker
from .client import AsyncCrawler, ProgressCallback
from .config import CrawlerConfig, StorageConfig
from .logging_setup import setup_logging, teardown_logging
from .progress import ProgressBar
from .retry import RetryStrategy
from .sitemap import SitemapParser
from .stats import CrawlerStats
from .storage import CSVStorage, DataStorage, JSONStorage, MultiStorage, SQLiteStorage

log = logging.getLogger("crawler.advanced")


class AdvancedCrawler:
    def __init__(self, config: CrawlerConfig | None = None, *, progress: ProgressCallback | None = None,
                 setup_logs: bool = True) -> None:
        self.config = config or CrawlerConfig()
        self.config.validate()
        cfg = self.config
        self._owns_logging = setup_logs
        if setup_logs:
            setup_logging(level=cfg.logging.level, console_level=cfg.logging.console_level, file=cfg.logging.file,
                          max_bytes=cfg.logging.max_bytes, backup_count=cfg.logging.backup_count,
                          json_format=cfg.logging.json)

        self.stats = CrawlerStats()
        self.storage = build_storage(cfg.storage)
        breaker = cfg.circuit_breaker
        self.crawler = AsyncCrawler(
            max_concurrent=cfg.limits.max_concurrent,
            max_depth=cfg.limits.max_depth,
            max_per_domain=cfg.limits.max_per_domain,
            connect_timeout=cfg.http.connect_timeout,
            read_timeout=cfg.http.read_timeout,
            total_timeout=cfg.http.total_timeout,
            user_agent=cfg.http.user_agent,
            proxy=cfg.http.proxy,
            cookies=cfg.http.cookies,
            requests_per_second=cfg.politeness.rate_limit,
            per_domain_rate=cfg.politeness.per_domain,
            min_delay=cfg.politeness.min_delay,
            jitter=cfg.politeness.jitter,
            respect_robots=cfg.politeness.respect_robots,
            retry_strategy=RetryStrategy(cfg.retry.max_retries, cfg.retry.backoff_factor,
                                         base_delay=cfg.retry.base_delay, max_delay=cfg.retry.max_delay,
                                         timeout_factor=cfg.retry.timeout_factor),
            circuit_breaker=CircuitBreaker(breaker.failure_threshold, breaker.min_requests, breaker.window,
                                           breaker.recovery_time) if breaker.enabled else None,
            storage=self.storage,
            stats=self.stats,
        )
        self.sitemap = SitemapParser(self._fetch_text, max_urls=cfg.start.max_sitemap_urls)
        if progress is not None:
            self._progress = progress
        elif cfg.progress.enabled:
            self._progress = ProgressBar()
        else:
            self._progress = _silent
        self.results: dict[str, dict[str, Any]] = {}
        self.sitemap_urls: list[str] = []
        self._closed = False

    @classmethod
    def from_config(cls, path: str | Path, **kwargs: Any) -> AdvancedCrawler:
        return cls(CrawlerConfig.load(path), **kwargs)

    async def crawl(self, start_urls: list[str] | None = None, max_pages: int | None = None) -> dict[str, Any]:
        """Обойти сайты из конфига (или start_urls). Адреса из sitemap добавляются к стартовым."""
        cfg = self.config
        urls = list(start_urls if start_urls is not None else cfg.start.urls)
        self.sitemap_urls = await self._collect_sitemap_urls(urls)
        start = list(dict.fromkeys(urls + self.sitemap_urls))
        if not start:
            raise ValueError("нет стартовых URL: задайте start.urls / start.sitemaps в конфиге или --urls")
        log.info("🚀 старт: %d URL (%d из sitemap), max_pages=%d, max_depth=%d",
                 len(start), len(self.sitemap_urls), max_pages or cfg.limits.max_pages, cfg.limits.max_depth)
        self.results = await self.crawler.crawl(
            start, max_pages or cfg.limits.max_pages,
            same_domain_only=cfg.filters.same_domain_only,
            include_patterns=cfg.filters.include, exclude_patterns=cfg.filters.exclude,
            on_progress=self._progress, progress_interval=cfg.progress.interval,
        )
        summary = self.stats.summary()
        log.info("🏁 готово: %d стр., успешно %d, ошибок %d, заблокировано %d, %.1f с",
                 summary["total_pages"], summary["successful"], summary["failed"], summary["blocked"],
                 summary["elapsed"])
        if cfg.report.json:
            self.export_to_json(cfg.report.json)
        if cfg.report.html:
            self.export_to_html_report(cfg.report.html)
        return self.results

    def get_stats(self) -> dict[str, Any]:
        return self.stats.summary()

    def export_to_json(self, filename: str | Path) -> Path:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._full_report(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        log.info("📊 статистика: %s", path)
        return path

    def export_to_html_report(self, filename: str | Path) -> Path:
        report = self._full_report()
        path = self.stats.export_to_html_report(filename, title="Отчёт краулера", extra={
            "Стартовые URL": self.config.start.urls,
            "URL из sitemap": f"{len(self.sitemap_urls)} шт.",
            "Повторы": {"Попыток всего": report["errors"]["attempts"], "Повторов": report["errors"]["retries"],
                        "Вылечено повтором": report["errors"]["recovered_by_retry"],
                        "Среднее время повтора, с": round(report["errors"]["avg_retry_time"], 2)},
            "Неудачные URL": [f"{url} — {error}" for url, error in report["failed_urls"].items()],
            "Заблокировано robots.txt": list(report["blocked_urls"]),
            "Хранилища": [f"{s.get('storage')}: сохранено {s.get('saved')}, ошибок {s.get('failed')}"
                          for s in report["storage"]],
            "Настройки": {"max_pages": self.config.limits.max_pages, "max_depth": self.config.limits.max_depth,
                          "max_concurrent": self.config.limits.max_concurrent,
                          "rate_limit": self.config.politeness.rate_limit,
                          "respect_robots": self.config.politeness.respect_robots,
                          "user_agent": self.config.http.user_agent},
        })
        log.info("📄 HTML-отчёт: %s", path)
        return path

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.crawler.close()
        finally:
            if self._owns_logging:
                teardown_logging()

    async def __aenter__(self) -> AdvancedCrawler:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.close()

    async def _collect_sitemap_urls(self, start_urls: list[str]) -> list[str]:
        sitemaps = list(self.config.start.sitemaps)
        if self.config.start.discover_sitemaps:
            for url in start_urls:
                sitemaps += await self.sitemap.discover(url, self.crawler.robots)
        found: dict[str, None] = {}
        for sitemap_url in dict.fromkeys(sitemaps):
            for url in await self.sitemap.fetch_sitemap(sitemap_url):
                found.setdefault(url, None)
        return list(found)

    async def _fetch_text(self, url: str) -> str | None:
        result = await self.crawler.fetch(url)
        return result.content if result.ok else None

    def _full_report(self) -> dict[str, Any]:
        storage = self.storage.get_stats() if self.storage else {}
        return {
            "summary": self.stats.summary(),
            "errors": self.crawler.error_report(),
            "failed_urls": self.crawler.failed_urls,
            "blocked_urls": self.crawler.blocked_urls,
            "sitemap": {"urls": len(self.sitemap_urls), "read": self.sitemap.sitemaps_read,
                        "problems": self.sitemap.problems},
            "storage": storage.get("storages", [storage] if storage else []),
            "config": self.config.to_dict(),
        }


def build_storage(configs: list[StorageConfig]) -> DataStorage | None:
    storages: list[DataStorage] = []
    for c in configs:
        if c.format == "jsonl":
            storages.append(JSONStorage(c.path, batch_size=c.batch_size))
        elif c.format == "json":
            storages.append(JSONStorage(c.path, lines=False, indent=c.indent, batch_size=c.batch_size))
        elif c.format == "csv":
            storages.append(CSVStorage(c.path, encoding=c.encoding, delimiter=c.delimiter, batch_size=c.batch_size))
        else:
            storages.append(SQLiteStorage(c.path, batch_size=c.batch_size))
    if not storages:
        return None
    return storages[0] if len(storages) == 1 else MultiStorage(*storages)


def _silent(stats: dict[str, Any]) -> None:
    pass
