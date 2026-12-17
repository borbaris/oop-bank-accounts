from __future__ import annotations

import json
import math
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .concurrency import domain_of
from .report import render_html_report


class CrawlerStats:
    def __init__(self, top_n: int = 10) -> None:
        self.top_n = top_n
        self._successful = 0
        self._failed = 0
        self._blocked = 0
        self._statuses: Counter[str] = Counter()
        self._domains: Counter[str] = Counter()
        self._errors: Counter[str] = Counter()
        self._depths: Counter[int] = Counter()
        self._content_types: Counter[str] = Counter()
        self._response_times: list[float] = []
        self._done_at: list[float] = []
        self._active_time = 0.0
        self._run_started: float | None = None
        self._started_at: datetime | None = None
        self._finished_at: datetime | None = None

    def start(self) -> None:
        if self._run_started is None:
            self._run_started = time.monotonic()
            self._started_at = self._started_at or datetime.now(UTC)

    def stop(self) -> None:
        if self._run_started is not None:
            self._active_time += time.monotonic() - self._run_started
            self._run_started = None
            self._finished_at = datetime.now(UTC)

    @property
    def elapsed(self) -> float:
        running = time.monotonic() - self._run_started if self._run_started is not None else 0.0
        return self._active_time + running

    def record_success(self, url: str, status: int | None, *, elapsed: float = 0.0, depth: int = 0,
                       content_type: str | None = None) -> None:
        self._successful += 1
        self._count(url, status, elapsed)
        self._depths[depth] += 1
        self._content_types[content_type or "unknown"] += 1

    def record_failure(self, url: str, status: int | None = None, error_type: str = "Unknown", *,
                       elapsed: float = 0.0) -> None:
        self._failed += 1
        self._count(url, status, elapsed)
        self._errors[error_type] += 1

    def record_blocked(self, url: str) -> None:
        self._blocked += 1

    def summary(self) -> dict[str, Any]:
        total = self._successful + self._failed
        elapsed = self.elapsed
        times = sorted(self._response_times)
        return {
            "total_pages": total,
            "successful": self._successful,
            "failed": self._failed,
            "blocked": self._blocked,
            "success_rate": self._successful / total if total else 0.0,
            "elapsed": elapsed,
            "pages_per_sec": total / elapsed if elapsed > 0 else 0.0,
            "avg_response_time": sum(times) / len(times) if times else 0.0,
            "p50_response_time": _percentile(times, 50),
            "p95_response_time": _percentile(times, 95),
            "status_codes": dict(sorted(self._statuses.items())),
            "top_domains": [{"domain": d, "pages": n} for d, n in self._domains.most_common(self.top_n) if n],
            "error_types": dict(self._errors.most_common()),
            "depths": {str(d): n for d, n in sorted(self._depths.items())},
            "content_types": dict(self._content_types.most_common()),
            "timeline": self._timeline(),
            "started_at": self._started_at.isoformat() if self._started_at else None,
            "finished_at": self._finished_at.isoformat() if self._finished_at else None,
        }

    def export_to_json(self, filename: str | Path) -> Path:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.summary(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def export_to_html_report(self, filename: str | Path, *, title: str = "Отчёт краулера",
                              extra: dict[str, Any] | None = None) -> Path:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_html_report(self.summary(), title=title, extra=extra or {}), encoding="utf-8")
        return path

    def _count(self, url: str, status: int | None, elapsed: float) -> None:
        self._statuses["нет ответа" if status is None else str(status)] += 1
        self._domains[domain_of(url)] += 1
        if elapsed > 0:
            self._response_times.append(elapsed)
        self._done_at.append(self.elapsed)

    def _timeline(self, points: int = 40) -> list[dict[str, float]]:
        if not self._done_at:
            return []
        end = max(self._done_at[-1], 1e-9)
        step = end / points
        result, i = [], 0
        for k in range(1, points + 1):
            t = step * k
            while i < len(self._done_at) and self._done_at[i] <= t + 1e-12:
                i += 1
            result.append({"t": round(t, 3), "pages": i})
        return result


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, math.ceil(p / 100 * len(sorted_values)) - 1)
    return sorted_values[index]
