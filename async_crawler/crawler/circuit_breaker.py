from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

log = logging.getLogger("crawler.circuit")


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(slots=True)
class _Circuit:
    state: CircuitState = CircuitState.CLOSED
    outcomes: deque[tuple[float, bool]] = field(default_factory=deque)  # (время, была ли ошибка)
    opened_at: float = 0.0
    trial_started_at: float | None = None
    times_opened: int = 0


class CircuitBreaker:
    def __init__(self, failure_threshold: float = 0.5, min_requests: int = 5,
                 window: float = 30.0, recovery_time: float = 30.0) -> None:
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, (int, float)) \
                or not 0 < failure_threshold <= 1:
            raise ValueError(f"failure_threshold должен быть в (0, 1], получено {failure_threshold!r}")
        if isinstance(min_requests, bool) or not isinstance(min_requests, int) or min_requests < 1:
            raise ValueError(f"min_requests должен быть целым ≥ 1, получено {min_requests!r}")
        for name, value in (("window", window), ("recovery_time", recovery_time)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
                raise ValueError(f"{name} должен быть конечным числом > 0, получено {value!r}")
        self.failure_threshold = float(failure_threshold)
        self.min_requests = min_requests
        self.window = float(window)
        self.recovery_time = float(recovery_time)
        self._circuits: dict[str, _Circuit] = {}

    def allow(self, domain: str) -> bool:
        circuit = self._get(domain)
        now = time.monotonic()
        if circuit.state is CircuitState.OPEN:
            if now - circuit.opened_at < self.recovery_time:
                return False
            circuit.state = CircuitState.HALF_OPEN
            circuit.trial_started_at = None
            log.info("🟡 %s — пауза прошла, пробный запрос", domain)
        if circuit.state is CircuitState.HALF_OPEN:
            trial_lost = circuit.trial_started_at is not None and now - circuit.trial_started_at > self.recovery_time
            if circuit.trial_started_at is not None and not trial_lost:
                return False
            circuit.trial_started_at = now
        return True

    def retry_in(self, domain: str) -> float:
        circuit = self._get(domain)
        if circuit.state is CircuitState.OPEN:
            return max(0.0, self.recovery_time - (time.monotonic() - circuit.opened_at))
        if circuit.state is CircuitState.HALF_OPEN:
            return min(1.0, self.recovery_time)
        return 0.0

    def record_success(self, domain: str) -> None:
        circuit = self._get(domain)
        if circuit.state is CircuitState.HALF_OPEN:
            circuit.state = CircuitState.CLOSED
            circuit.outcomes.clear()
            circuit.trial_started_at = None
            log.info("🟢 %s — пробный запрос успешен, домен снова доступен", domain)
        elif circuit.state is CircuitState.CLOSED:
            self._note(circuit, failed=False)

    def record_failure(self, domain: str) -> None:
        circuit = self._get(domain)
        if circuit.state is CircuitState.HALF_OPEN:
            self._open(domain, circuit, "пробный запрос тоже не удался")
        elif circuit.state is CircuitState.CLOSED:
            self._note(circuit, failed=True)
            total = len(circuit.outcomes)
            failures = sum(failed for _, failed in circuit.outcomes)
            if total >= self.min_requests and failures / total >= self.failure_threshold:
                self._open(domain, circuit, f"ошибок {failures} из {total} за {self.window:g} с")

    def state(self, domain: str) -> CircuitState:
        circuit = self._circuits.get(domain.lower())
        return circuit.state if circuit else CircuitState.CLOSED

    def get_stats(self) -> dict[str, Any]:
        return {
            domain: {"state": c.state.value, "times_opened": c.times_opened,
                     "recent_requests": len(c.outcomes),
                     "recent_failures": sum(failed for _, failed in c.outcomes)}
            for domain, c in self._circuits.items()
        }

    def _get(self, domain: str) -> _Circuit:
        return self._circuits.setdefault(domain.lower(), _Circuit())

    def _note(self, circuit: _Circuit, *, failed: bool) -> None:
        now = time.monotonic()
        circuit.outcomes.append((now, failed))
        while circuit.outcomes and circuit.outcomes[0][0] < now - self.window:
            circuit.outcomes.popleft()

    def _open(self, domain: str, circuit: _Circuit, reason: str) -> None:
        circuit.state = CircuitState.OPEN
        circuit.opened_at = time.monotonic()
        circuit.trial_started_at = None
        circuit.times_opened += 1
        log.warning("🔴 %s — домен отключён на %.0f с: %s", domain, self.recovery_time, reason)
