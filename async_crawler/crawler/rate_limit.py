from __future__ import annotations

import asyncio
import random
import time
from collections import Counter, deque
from typing import Any

GLOBAL_KEY = "*"


class RateLimiter:
    """Темп запросов: не чаще requests_per_second и не реже min_delay между запросами,
    плюс случайная добавка jitter, Crawl-delay сайта и экспоненциальный backoff после ошибок.

    per_domain=True — у каждого домена свой темп; False — один общий на все домены.
    """

    def __init__(
        self,
        requests_per_second: float | None = 1.0,
        per_domain: bool = True,
        *,
        min_delay: float = 0.0,
        jitter: float = 0.0,
        backoff_base: float = 1.0,
        max_backoff: float = 60.0,
        window: float = 5.0,
        rng: random.Random | None = None,
    ) -> None:
        if requests_per_second is not None:
            _check_number("requests_per_second", requests_per_second, allow_zero=False)
        for name, value in (("min_delay", min_delay), ("jitter", jitter)):
            _check_number(name, value, allow_zero=True)
        for name, value in (("backoff_base", backoff_base), ("max_backoff", max_backoff), ("window", window)):
            _check_number(name, value, allow_zero=False)
        if not isinstance(per_domain, bool):
            raise TypeError(f"per_domain должен быть bool, получено {per_domain!r}")

        self.requests_per_second = requests_per_second
        self.per_domain = per_domain
        self.min_delay = float(min_delay)
        self.jitter = float(jitter)
        self.backoff_base = float(backoff_base)
        self.max_backoff = float(max_backoff)
        self._window = float(window)
        self._rng = rng or random.Random()

        self._next_at: dict[str, float] = {}     # ключ → самое раннее время следующего запроса
        self._domain_delay: dict[str, float] = {}  # Crawl-delay из robots.txt
        self._failures: Counter[str] = Counter()

        self._requests: Counter[str] = Counter()
        self._last_at: dict[str, float] = {}
        self._gap_sum: Counter[str] = Counter()
        self._gap_count: Counter[str] = Counter()
        self._waited_total = 0.0
        self._recent: deque[float] = deque()

    @property
    def base_interval(self) -> float:
        rate_interval = 1 / self.requests_per_second if self.requests_per_second else 0.0
        return max(rate_interval, self.min_delay)

    def interval_for(self, domain: str | None = None) -> float:
        return max(self.base_interval, self._domain_delay.get(_norm(domain), 0.0))

    async def acquire(self, domain: str | None = None) -> float:
        domain = _norm(domain)
        key = domain if self.per_domain else GLOBAL_KEY
        now = time.monotonic()
        start = max(now, self._next_at.get(key, now))
        self._next_at[key] = start + self.interval_for(domain) + self._rng.uniform(0, self.jitter)
        wait = start - now
        if wait > 0:
            await asyncio.sleep(wait)
        self._record(key, start, wait)
        return wait

    def set_domain_delay(self, domain: str, seconds: float) -> None:
        _check_number("seconds", seconds, allow_zero=True)
        domain = _norm(domain)
        if seconds:
            self._domain_delay[domain] = float(seconds)
        else:
            self._domain_delay.pop(domain, None)

    def report_failure(self, domain: str | None = None, retry_after: float | None = None) -> float:
        domain = _norm(domain)
        self._failures[domain] += 1
        if retry_after is not None and retry_after >= 0:
            delay = min(retry_after, self.max_backoff)
        else:
            delay = min(self.backoff_base * 2 ** (self._failures[domain] - 1), self.max_backoff)
        key = domain if self.per_domain else GLOBAL_KEY
        self._next_at[key] = max(self._next_at.get(key, 0.0), time.monotonic() + delay)
        return delay

    def report_success(self, domain: str | None = None) -> None:
        self._failures.pop(_norm(domain), None)

    def get_stats(self) -> dict[str, Any]:
        now = time.monotonic()
        self._forget_old(now)
        total = sum(self._requests.values())
        gaps = sum(self._gap_count.values())
        return {
            "requests": total,
            "current_rps": len(self._recent) / self._window,
            "avg_delay": sum(self._gap_sum.values()) / gaps if gaps else 0.0,
            "avg_wait": self._waited_total / total if total else 0.0,
            "base_interval": self.base_interval,
            "domains": {
                key: {
                    "requests": self._requests[key],
                    "avg_delay": self._gap_sum[key] / self._gap_count[key] if self._gap_count[key] else 0.0,
                    "interval": self.interval_for(None if key == GLOBAL_KEY else key),
                    "failures": self._failures.get(key, 0),
                }
                for key in self._requests
            },
        }

    def _record(self, key: str, at: float, wait: float) -> None:
        self._requests[key] += 1
        if key in self._last_at:
            self._gap_sum[key] += at - self._last_at[key]
            self._gap_count[key] += 1
        self._last_at[key] = at
        self._waited_total += wait
        self._recent.append(at)
        self._forget_old(at)

    def _forget_old(self, now: float) -> None:
        while self._recent and self._recent[0] <= now - self._window:
            self._recent.popleft()


def _norm(domain: str | None) -> str:
    return domain.lower() if domain else GLOBAL_KEY


def _check_number(name: str, value: object, *, allow_zero: bool) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
            or value < 0 or (value == 0 and not allow_zero) or value == float("inf"):
        bound = "≥ 0" if allow_zero else "> 0"
        raise ValueError(f"{name} должен быть конечным числом {bound}, получено {value!r}")
