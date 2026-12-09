from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit


@dataclass(slots=True)
class _DomainSlot:
    semaphore: asyncio.Semaphore
    users: int = 0


class SemaphoreManager:
    def __init__(self, max_concurrent: int, max_per_domain: int | None = None) -> None:
        _check_positive("max_concurrent", max_concurrent)
        if max_per_domain is not None:
            _check_positive("max_per_domain", max_per_domain)
        self._max_concurrent = max_concurrent
        self._max_per_domain = max_per_domain or max_concurrent
        self._global = asyncio.Semaphore(max_concurrent)
        self._domains: dict[str, _DomainSlot] = {}
        self._active: Counter[str] = Counter()
        self._peak_total = 0
        self._peak_by_domain: Counter[str] = Counter()
        self._waited = 0

    @asynccontextmanager
    async def slot(self, url: str) -> AsyncIterator[None]:
        domain = domain_of(url)
        slot = self._domains.get(domain)
        if slot is None:
            slot = self._domains[domain] = _DomainSlot(asyncio.Semaphore(self._max_per_domain))
        slot.users += 1
        if slot.semaphore.locked() or self._global.locked():
            self._waited += 1
        try:
            async with slot.semaphore, self._global:
                self._active[domain] += 1
                self._peak_total = max(self._peak_total, self.active)
                self._peak_by_domain[domain] = max(self._peak_by_domain[domain], self._active[domain])
                try:
                    yield
                finally:
                    self._active[domain] -= 1
                    if not self._active[domain]:
                        del self._active[domain]
        finally:
            slot.users -= 1
            if slot.users == 0:
                del self._domains[domain]

    @property
    def active(self) -> int:
        return sum(self._active.values())

    @property
    def active_by_domain(self) -> dict[str, int]:
        return dict(self._active)

    @property
    def waiting(self) -> int:
        return sum(s.users for s in self._domains.values()) - self.active

    def get_stats(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "waiting": self.waiting,
            "active_by_domain": self.active_by_domain,
            "peak_active": self._peak_total,
            "peak_by_domain": dict(self._peak_by_domain),
            "waited": self._waited,
            "max_concurrent": self._max_concurrent,
            "max_per_domain": self._max_per_domain,
        }


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or url).lower()


def _check_positive(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} должен быть целым ≥ 1, получено {value!r}")
