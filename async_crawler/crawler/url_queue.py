from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .concurrency import domain_of
from .parser import normalize_url

log = logging.getLogger("crawler.queue")


class UrlState(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    PROCESSED = "processed"
    FAILED = "failed"
    MERGED = "merged"
    BLOCKED = "blocked"


@dataclass(slots=True)
class _Entry:
    state: UrlState
    depth: int
    domain: str
    error: str | None = None


class CrawlerQueue:
    def __init__(self, max_urls: int | None = None, max_per_domain: int | None = None) -> None:
        for name, value in (("max_urls", max_urls), ("max_per_domain", max_per_domain)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ValueError(f"{name} должен быть целым ≥ 1 или None, получено {value!r}")
        self._max_urls = max_urls
        self._max_per_domain = max_per_domain
        self._entries: dict[str, _Entry] = {}
        self._heaps: dict[str, list[tuple[int, int, str]]] = {}
        self._busy: Counter[str] = Counter()
        self._order = itertools.count()
        self._counts: Counter[UrlState] = Counter()
        self._handed_out = 0
        self._closed = False
        self._changed = asyncio.Event()

    def add_url(self, url: str, priority: int = 0, *, depth: int = 0) -> bool:
        if not isinstance(url, str):
            raise TypeError(f"URL должен быть строкой, получено {type(url).__name__}")
        for name, value in (("priority", priority), ("depth", depth)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} должен быть целым, получено {value!r}")
        if depth < 0:
            raise ValueError(f"depth не может быть отрицательной, получено {depth}")

        normalized = normalize_url(url.strip())
        if normalized is None:
            log.debug("не URL для обхода: %r", url)
            return False
        if normalized in self._entries:
            return False
        domain = domain_of(normalized)
        self._set(normalized, _Entry(UrlState.QUEUED, depth, domain))
        heapq.heappush(self._heaps.setdefault(domain, []), (-priority, next(self._order), normalized))
        self._changed.set()
        return True

    async def get_next(self) -> str | None:
        while True:
            if self._closed or self._limit_reached():
                return None
            url = self._pop()
            if url is not None:
                return url
            if self._counts[UrlState.IN_PROGRESS] == 0:
                return None
            self._changed.clear()
            await self._changed.wait()

    def mark_processed(self, url: str) -> None:
        self._finish(url, UrlState.PROCESSED)

    def mark_failed(self, url: str, error: str) -> None:
        self._finish(url, UrlState.FAILED, str(error))

    def mark_blocked(self, url: str, reason: str) -> None:
        self._finish(url, UrlState.BLOCKED, str(reason))
        self._handed_out -= 1

    def mark_seen(self, url: str) -> None:
        normalized = normalize_url(url)
        if normalized is None:
            return
        entry = self._entries.get(normalized)
        if entry is None:
            self._set(normalized, _Entry(UrlState.MERGED, 0, domain_of(normalized)))
        elif entry.state is UrlState.QUEUED:
            self._move(entry, UrlState.MERGED)

    def close(self) -> None:
        self._closed = True
        self._changed.set()

    def depth_of(self, url: str) -> int:
        return self._entry(url).depth

    def is_known(self, url: str) -> bool:
        normalized = normalize_url(url) if isinstance(url, str) else None
        return normalized is not None and normalized in self._entries

    @property
    def failed(self) -> dict[str, str]:
        return self._with_state(UrlState.FAILED)

    @property
    def blocked(self) -> dict[str, str]:
        return self._with_state(UrlState.BLOCKED)

    def _with_state(self, state: UrlState) -> dict[str, str]:
        return {url: e.error or "" for url, e in self._entries.items() if e.state is state}

    def get_stats(self) -> dict[str, Any]:
        return {
            "queued": self._counts[UrlState.QUEUED],
            "in_progress": self._counts[UrlState.IN_PROGRESS],
            "processed": self._counts[UrlState.PROCESSED],
            "failed": self._counts[UrlState.FAILED],
            "merged": self._counts[UrlState.MERGED],
            "blocked": self._counts[UrlState.BLOCKED],
            "seen": len(self._entries),
            "handed_out": self._handed_out,
            "limit": self._max_urls,
        }

    def __len__(self) -> int:
        return self._counts[UrlState.QUEUED]

    def _pop(self) -> str | None:
        best: tuple[int, int, str] | None = None
        for domain, heap in list(self._heaps.items()):
            while heap and self._entries[heap[0][2]].state is not UrlState.QUEUED:
                heapq.heappop(heap)
            if not heap:
                del self._heaps[domain]
            elif self._has_room(domain) and (best is None or heap[0] < best):
                best = heap[0]
        if best is None:
            return None
        url = best[2]
        entry = self._entries[url]
        heapq.heappop(self._heaps[entry.domain])
        self._move(entry, UrlState.IN_PROGRESS)
        self._busy[entry.domain] += 1
        self._handed_out += 1
        return url

    def _has_room(self, domain: str) -> bool:
        return self._max_per_domain is None or self._busy[domain] < self._max_per_domain

    def _finish(self, url: str, state: UrlState, error: str | None = None) -> None:
        entry = self._entry(url)
        if entry.state is not UrlState.IN_PROGRESS:
            raise ValueError(f"{url} сейчас не в работе (состояние {entry.state.value})")
        entry.error = error
        self._move(entry, state)
        self._busy[entry.domain] -= 1
        if not self._busy[entry.domain]:
            del self._busy[entry.domain]
        self._changed.set()

    def _limit_reached(self) -> bool:
        return self._max_urls is not None and self._handed_out >= self._max_urls

    def _entry(self, url: str) -> _Entry:
        normalized = normalize_url(url) if isinstance(url, str) else None
        entry = self._entries.get(normalized) if normalized else None
        if entry is None:
            raise KeyError(f"URL не из этой очереди: {url!r}")
        return entry

    def _set(self, url: str, entry: _Entry) -> None:
        self._entries[url] = entry
        self._counts[entry.state] += 1

    def _move(self, entry: _Entry, state: UrlState) -> None:
        self._counts[entry.state] -= 1
        self._counts[state] += 1
        entry.state = state
