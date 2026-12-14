from __future__ import annotations

from enum import StrEnum


class ErrorKind(StrEnum):
    HTTP = "http"
    TIMEOUT = "timeout"
    NETWORK = "network"
    INVALID_URL = "invalid_url"
    ROBOTS = "robots"
    PARSE = "parse"
    CIRCUIT_OPEN = "circuit_open"


class FetchError(Exception):
    def __init__(self, url: str, kind: ErrorKind, message: str, status: int | None = None,
                 retry_after: float | None = None, attempt: int = 1) -> None:
        super().__init__(f"{url}: {kind.value}: {message}")
        self.url = url
        self.kind = kind
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.attempt = attempt

    def to_dict(self) -> dict[str, object]:
        return {
            "type": type(self).__name__,
            "kind": self.kind.value,
            "status": self.status,
            "message": self.message,
            "attempts": self.attempt,
        }


class TransientError(FetchError):
    pass


class RequestTimeoutError(TransientError):
    pass


class TooManyRequestsError(TransientError):
    pass


class ServerError(TransientError):
    pass


class CircuitOpenError(TransientError):
    pass


class NetworkError(FetchError):
    pass


class PermanentError(FetchError):
    pass


class ParseError(FetchError):
    pass


RETRY_LATER_STATUSES = frozenset({408, 503})


def error_class(kind: ErrorKind, status: int | None = None) -> type[FetchError]:
    match kind:
        case ErrorKind.TIMEOUT:
            return RequestTimeoutError
        case ErrorKind.NETWORK:
            return NetworkError
        case ErrorKind.PARSE:
            return ParseError
        case ErrorKind.CIRCUIT_OPEN:
            return CircuitOpenError
        case ErrorKind.INVALID_URL | ErrorKind.ROBOTS:
            return PermanentError
    if status == 429:
        return TooManyRequestsError
    if status in RETRY_LATER_STATUSES:
        return TransientError
    if status is not None and status >= 500:
        return ServerError
    return PermanentError


def make_error(url: str, kind: ErrorKind, message: str, status: int | None = None,
               retry_after: float | None = None, attempt: int = 1) -> FetchError:
    return error_class(kind, status)(url, kind, message, status, retry_after, attempt)
