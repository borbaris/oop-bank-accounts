from .client import AsyncCrawler, ErrorKind, FetchError, FetchResult

__all__ = ["AsyncCrawler", "ErrorKind", "FetchError", "FetchResult"]

import logging as _logging

_logging.getLogger("crawler").addHandler(_logging.NullHandler())
