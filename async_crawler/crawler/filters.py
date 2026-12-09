from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum
from urllib.parse import urlsplit

BINARY_EXTENSIONS = frozenset({
    ".pdf", ".zip", ".gz", ".tar", ".rar", ".7z", ".exe", ".dmg", ".iso",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
    ".mp3", ".mp4", ".avi", ".mov", ".webm", ".css", ".js", ".woff", ".woff2",
})


class SkipReason(StrEnum):
    BINARY = "binary"
    OTHER_DOMAIN = "other_domain"
    EXCLUDED = "excluded"
    NOT_INCLUDED = "not_included"


class UrlFilter:
    def __init__(
        self,
        *,
        same_domain_only: bool = True,
        include_patterns: Iterable[str] | None = None,
        exclude_patterns: Iterable[str] | None = None,
    ) -> None:
        self.same_domain_only = same_domain_only
        self._include = _compile("include_patterns", include_patterns)
        self._exclude = _compile("exclude_patterns", exclude_patterns)
        self._hosts: set[str] = set()

    def allow_host_of(self, url: str) -> None:
        host = _host(url)
        if host:
            self._hosts.add(host)

    def skip_reason(self, url: str) -> SkipReason | None:
        path = urlsplit(url).path.lower()
        if any(path.endswith(ext) for ext in BINARY_EXTENSIONS):
            return SkipReason.BINARY
        if self.same_domain_only and _host(url) not in self._hosts:
            return SkipReason.OTHER_DOMAIN
        if any(p.search(url) for p in self._exclude):
            return SkipReason.EXCLUDED
        if self._include and not any(p.search(url) for p in self._include):
            return SkipReason.NOT_INCLUDED
        return None


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def _compile(name: str, patterns: Iterable[str] | None) -> list[re.Pattern[str]]:
    if patterns is None:
        return []
    if isinstance(patterns, str):
        raise TypeError(f"{name} — это список паттернов, а не одна строка: [{patterns!r}]")
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except (re.error, TypeError) as exc:
            raise ValueError(f"{name}: неверный паттерн {pattern!r}: {exc}") from exc
    return compiled
