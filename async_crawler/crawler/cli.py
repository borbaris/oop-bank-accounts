from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from .advanced import AdvancedCrawler
from .config import LOG_LEVELS, ConfigError, CrawlerConfig, StorageConfig, storage_for_output


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crawler.py",
        description="Асинхронный веб-краулер: обход сайтов с robots.txt, rate limit, повторами и отчётами.",
        epilog="Пример: python crawler.py --urls https://books.toscrape.com --max-pages 50 "
               "--output results.jsonl --report report.html",
    )
    parser.add_argument("--urls", nargs="+", metavar="URL", help="стартовые URL")
    parser.add_argument("--config", metavar="FILE", help="конфиг YAML или JSON")
    parser.add_argument("--max-pages", type=_positive_int, metavar="N", help="максимум страниц")
    parser.add_argument("--max-depth", type=_non_negative_int, metavar="N", help="максимальная глубина")
    parser.add_argument("--max-concurrent", type=_positive_int, metavar="N", help="одновременных запросов")
    parser.add_argument("--output", action="append", metavar="FILE",
                        help="куда сохранить страницы: .json, .jsonl, .csv, .db (можно несколько раз)")
    parser.add_argument("--respect-robots", action=argparse.BooleanOptionalAction, default=None,
                        help="соблюдать robots.txt (по умолчанию — да; --no-respect-robots отключает)")
    parser.add_argument("--rate-limit", type=_positive_float, metavar="RPS", help="запросов в секунду на домен")
    parser.add_argument("--sitemap", action="append", metavar="URL", help="взять стартовые URL из sitemap.xml")
    parser.add_argument("--discover-sitemaps", action="store_true", help="найти sitemap стартовых сайтов")
    parser.add_argument("--report", metavar="FILE", help="HTML-отчёт со статистикой")
    parser.add_argument("--stats", metavar="FILE", help="статистика в JSON")
    parser.add_argument("--log-file", metavar="FILE", help="файл лога (с ротацией)")
    parser.add_argument("--log-level", choices=LOG_LEVELS, type=str.upper, help="уровень лога в файле")
    parser.add_argument("--verbose", "-v", action="store_true", help="подробный лог и в консоли (INFO)")
    parser.add_argument("--quiet", "-q", action="store_true", help="без прогресс-бара")
    return parser


def config_from_args(args: argparse.Namespace) -> CrawlerConfig:
    config = CrawlerConfig.load(args.config) if args.config else CrawlerConfig()
    if args.urls:
        config.start.urls = args.urls
    if args.sitemap:
        config.start.sitemaps = args.sitemap
    if args.discover_sitemaps:
        config.start.discover_sitemaps = True
    for name in ("max_pages", "max_depth", "max_concurrent"):
        if getattr(args, name) is not None:
            setattr(config.limits, name, getattr(args, name))
    if args.respect_robots is not None:
        config.politeness.respect_robots = args.respect_robots
    if args.rate_limit is not None:
        config.politeness.rate_limit = args.rate_limit
    if args.output:
        config.storage = [_output(path) for path in args.output]
    if args.report:
        config.report.html = args.report
    if args.stats:
        config.report.json = args.stats
    if args.log_file:
        config.logging.file = args.log_file
    if args.log_level:
        config.logging.level = args.log_level
    if args.verbose:
        config.logging.console_level = "INFO"
    if args.quiet:
        config.progress.enabled = False
    config.validate()
    if not (config.start.urls or config.start.sitemaps):
        raise ConfigError("нет стартовых URL: укажите --urls, --sitemap или start.urls в --config")
    return config


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = config_from_args(args)
    except ConfigError as exc:
        parser.error(str(exc))
    try:
        return asyncio.run(_run(config))
    except KeyboardInterrupt:
        print("\nПрервано. Сохранённые данные дописаны.", file=sys.stderr)
        return 130


async def _run(config: CrawlerConfig) -> int:
    async with AdvancedCrawler(config) as crawler:
        await crawler.crawl()
        stats = crawler.get_stats()
    print(f"Обработано: {stats['total_pages']} страниц, успешно {stats['successful']}, "
          f"ошибок {stats['failed']}, заблокировано robots.txt {stats['blocked']}, "
          f"{stats['elapsed']:.1f} с ({stats['pages_per_sec']:.1f} стр/с)")
    for storage in config.storage:
        print(f"Данные: {storage.path}")
    for path in (config.report.html, config.report.json, config.logging.file):
        if path:
            print(f"Файл: {path}")
    return 0 if stats["successful"] else 1


def _output(path: str) -> StorageConfig:
    return storage_for_output(path)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("нужно целое ≥ 1")
    return number


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("нужно целое ≥ 0")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not number > 0:
        raise argparse.ArgumentTypeError("нужно число > 0")
    return number
