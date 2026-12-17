from __future__ import annotations

import sys
from typing import Any, TextIO


def estimate(stats: dict[str, Any]) -> dict[str, float | int | None]:
    done = stats["processed"] + stats["failed"]
    known = done + stats["queued"] + stats["in_progress"]
    limit = stats.get("limit")
    total = min(known, limit) if limit else known
    total = max(total, done)
    speed = stats["pages_per_sec"]
    remaining = total - done
    eta = 0.0 if remaining <= 0 else (remaining / speed if speed > 0 else None)
    return {"done": done, "total": total, "percent": 100 * done / total if total else 0.0, "eta": eta}


def format_bar(stats: dict[str, Any], width: int = 24) -> str:
    est = estimate(stats)
    filled = round(width * est["percent"] / 100)
    eta = "—" if est["eta"] is None else _duration(est["eta"])
    active = stats.get("concurrency", {}).get("active", stats["in_progress"])
    return (f"[{'█' * filled}{'░' * (width - filled)}] {est['percent']:5.1f}% {est['done']}/{est['total']} | "
            f"⚡ {stats['pages_per_sec']:.1f} стр/с | ⏳ ещё {eta} | 🔄 активно {active} | "
            f"очередь {stats['queued']} | ❌ {stats['failed']} | 🚫 {stats.get('blocked', 0)}")


class ProgressBar:
    def __init__(self, stream: TextIO | None = None, width: int = 24) -> None:
        self.stream = stream or sys.stderr
        self.width = width
        self._tty = getattr(self.stream, "isatty", lambda: False)()

    def __call__(self, stats: dict[str, Any]) -> None:
        line = format_bar(stats, self.width)
        if self._tty:
            self.stream.write("\r\033[2K" + line + ("\n" if stats.get("finished") else ""))
        else:
            self.stream.write(line + "\n")
        self.stream.flush()


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} с"
    minutes, sec = divmod(int(seconds), 60)
    return f"{minutes} мин {sec:02d} с"
