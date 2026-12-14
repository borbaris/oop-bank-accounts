from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

from .errors import NetworkError, PermanentError, ServerError, TooManyRequestsError, TransientError

log = logging.getLogger("crawler.retry")

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_retries: int | None = None
    base_delay: float | None = None
    backoff_factor: float | None = None


@dataclass(frozen=True, slots=True)
class RetryContext:
    attempt: int = 1
    timeout_scale: float = 1.0


_current: ContextVar[RetryContext] = ContextVar("retry_context", default=RetryContext())


def current_retry() -> RetryContext:
    return _current.get()


class RetryStrategy:
    def __init__(
        self,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        retry_on: Iterable[type[BaseException]] | None = None,
        *,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        timeout_factor: float = 1.5,
        policies: Mapping[type[BaseException], RetryPolicy] | None = None,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError(f"max_retries должен быть целым ≥ 0, получено {max_retries!r}")
        for name, value, minimum in (("backoff_factor", backoff_factor, 1), ("base_delay", base_delay, 0),
                                     ("max_delay", max_delay, 0), ("timeout_factor", timeout_factor, 1)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value < float("inf"):
                raise ValueError(f"{name} должен быть конечным числом ≥ {minimum}, получено {value!r}")
        self.max_retries = max_retries
        self.backoff_factor = float(backoff_factor)
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.timeout_factor = float(timeout_factor)
        self.retry_on = _exception_types(retry_on if retry_on is not None else (TransientError, NetworkError))
        self.policies: dict[type[BaseException], RetryPolicy] = {
            ServerError: RetryPolicy(max_retries=1),                    # 500: сервер сломан, долго ждать нет смысла
            TooManyRequestsError: RetryPolicy(base_delay=base_delay * 4),  # 429: сервер просит притормозить
            **_check_policies(policies or {}),
        }
        self._stats = _Stats()

    async def execute_with_retry(self, coro: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        if inspect.isawaitable(coro):
            raise TypeError("нужна функция, а не уже созданная корутина: execute_with_retry(f, x), а не (f(x))")
        if not callable(coro):
            raise TypeError(f"coro должна быть асинхронной функцией, получено {type(coro).__name__}")

        retries: Counter[type[BaseException]] = Counter()
        self._stats.calls += 1
        delay = 0.0
        attempt = 0
        where = _where(coro, None, args)
        while True:
            attempt += 1
            token = _current.set(RetryContext(attempt, self.timeout_factor ** (attempt - 1)))
            started = time.monotonic()
            try:
                result = await coro(*args, **kwargs)
            except Exception as exc:
                self._stats.note_error(exc, attempt, delay, time.monotonic() - started)
                next_delay = self._retry_delay(exc, retries, attempt - 1)
                where = _where(coro, exc)
                if next_delay is None:
                    self._stats.note_final_failure(exc, where)
                    _log_give_up(exc, where, attempt, self._is_retryable(exc))
                    raise
                retries[_policy_key(type(exc), self.policies)] += 1
                log.warning("🔁 %s — %s: %s; попытка %d из %d, следующая через %.2f с",
                            where, type(exc).__name__, _message(exc), attempt, self.max_retries + 1, next_delay)
                delay = next_delay
                await asyncio.sleep(delay)
            else:
                self._stats.note_success(attempt, delay, time.monotonic() - started)
                if attempt > 1:
                    log.info("✅ %s — успех с попытки %d", where, attempt)
                return result
            finally:
                _current.reset(token)

    def retry_delay(self, exc: BaseException, retry_number: int) -> float:
        policy = self._policy(type(exc))
        delay = policy.base_delay * policy.backoff_factor ** (retry_number - 1)
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, self.max_delay)

    def max_retries_for(self, error_type: type[BaseException]) -> int:
        return min(self._policy(error_type).max_retries, self.max_retries)

    def get_stats(self) -> dict[str, Any]:
        return self._stats.as_dict()

    def _is_retryable(self, exc: BaseException) -> bool:
        return isinstance(exc, self.retry_on)

    def _retry_delay(self, exc: BaseException, retries: Counter[type[BaseException]], done: int) -> float | None:
        if not self._is_retryable(exc) or done >= self.max_retries:
            return None
        key = _policy_key(type(exc), self.policies)
        if retries[key] >= self.max_retries_for(type(exc)):
            return None
        return self.retry_delay(exc, retries[key] + 1)

    def _policy(self, error_type: type[BaseException]) -> RetryPolicy:
        own = self.policies.get(_policy_key(error_type, self.policies), RetryPolicy())
        return RetryPolicy(
            max_retries=self.max_retries if own.max_retries is None else own.max_retries,
            base_delay=self.base_delay if own.base_delay is None else own.base_delay,
            backoff_factor=self.backoff_factor if own.backoff_factor is None else own.backoff_factor,
        )


class _Stats:
    def __init__(self) -> None:
        self.calls = 0
        self.succeeded = 0
        self.failed = 0
        self.attempts = 0
        self.retries = 0
        self.recovered = 0
        self.retry_time = 0.0
        self.errors_by_type: Counter[str] = Counter()
        self.permanent: dict[str, str] = {}
        self.gave_up: dict[str, str] = {}

    def _attempt_done(self, attempt: int, delay: float, elapsed: float) -> None:
        self.attempts += 1
        if attempt > 1:
            self.retries += 1
            self.retry_time += delay + elapsed

    def note_error(self, exc: BaseException, attempt: int, delay: float, elapsed: float) -> None:
        self._attempt_done(attempt, delay, elapsed)
        self.errors_by_type[type(exc).__name__] += 1

    def note_success(self, attempt: int, delay: float, elapsed: float) -> None:
        self._attempt_done(attempt, delay, elapsed)
        self.succeeded += 1
        if attempt > 1:
            self.recovered += 1

    def note_final_failure(self, exc: BaseException, where: str) -> None:
        self.failed += 1
        target = self.permanent if isinstance(exc, PermanentError) else self.gave_up
        target[where] = f"{type(exc).__name__}: {_message(exc)}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "attempts": self.attempts,
            "retries": self.retries,
            "recovered": self.recovered,
            "avg_retry_time": self.retry_time / self.retries if self.retries else 0.0,
            "errors_by_type": dict(self.errors_by_type),
            "permanent_errors": dict(self.permanent),
            "gave_up": dict(self.gave_up),
        }


def _policy_key(error_type: type[BaseException], policies: Mapping[type[BaseException], RetryPolicy]) -> type:
    for cls in error_type.__mro__:
        if cls in policies:
            return cls
    return error_type


def _exception_types(types: Iterable[type[BaseException]]) -> tuple[type[BaseException], ...]:
    result = tuple(types)
    if not all(isinstance(t, type) and issubclass(t, BaseException) for t in result):
        raise TypeError(f"retry_on — список классов исключений, получено {result!r}")
    return result


def _check_policies(policies: Mapping[type[BaseException], RetryPolicy]) -> dict[type[BaseException], RetryPolicy]:
    for error_type, policy in policies.items():
        _exception_types([error_type])
        if not isinstance(policy, RetryPolicy):
            raise TypeError(f"политика для {error_type.__name__} должна быть RetryPolicy, получено {policy!r}")
    return dict(policies)


def _where(coro: Callable[..., Any], exc: BaseException | None, args: tuple[Any, ...] = ()) -> str:
    url = getattr(exc, "url", None)
    if url:
        return url
    if args and isinstance(args[0], str):
        return args[0]
    return getattr(coro, "__qualname__", repr(coro))


def _message(exc: BaseException) -> str:
    return getattr(exc, "message", None) or str(exc) or type(exc).__name__


def _log_give_up(exc: BaseException, where: str, attempt: int, retryable: bool) -> None:
    if retryable:
        log.error("❌ %s — %s: %s; лимит повторов исчерпан, попыток: %d", where, type(exc).__name__,
                  _message(exc), attempt)
    else:
        log.warning("❌ %s — %s: %s; не повторяем (попытка %d)", where, type(exc).__name__, _message(exc), attempt)
