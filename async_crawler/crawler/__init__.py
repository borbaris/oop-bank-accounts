from .client import AsyncCrawler, ErrorKind, FetchError, FetchResult, format_progress
from .concurrency import SemaphoreManager
from .filters import SkipReason, UrlFilter
from .parser import HTMLParser, normalize_url
from .url_queue import CrawlerQueue, UrlState

__all__ = [
    "AsyncCrawler", "CrawlerQueue", "ErrorKind", "FetchError", "FetchResult", "HTMLParser",
    "SemaphoreManager", "SkipReason", "UrlFilter", "UrlState", "format_progress", "normalize_url",
]

import logging as _logging

_logging.getLogger("crawler").addHandler(_logging.NullHandler())
