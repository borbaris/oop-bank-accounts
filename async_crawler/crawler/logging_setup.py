"""Логи в консоль и в файл с ротацией. Разные уровни для консоли и файла; файл — текст или JSON Lines."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

TEXT_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_MARK = "_crawler_handler"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False)


def setup_logging(*, level: str = "INFO", console_level: str = "WARNING", file: str | Path | None = None,
                  max_bytes: int = 5_000_000, backup_count: int = 3, json_format: bool = False,
                  stream: TextIO | None = None) -> list[logging.Handler]:
    teardown_logging()
    logger = logging.getLogger("crawler")
    handlers: list[logging.Handler] = []

    console = logging.StreamHandler(stream or sys.stderr)
    console.setLevel(console_level.upper())
    console.setFormatter(logging.Formatter(TEXT_FORMAT, DATE_FORMAT))
    handlers.append(console)

    if file is not None:
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        file_handler.setLevel(level.upper())
        file_handler.setFormatter(JsonFormatter() if json_format else logging.Formatter(TEXT_FORMAT, DATE_FORMAT))
        handlers.append(file_handler)

    for handler in handlers:
        setattr(handler, _MARK, True)
        logger.addHandler(handler)
    logger.setLevel(min(h.level for h in handlers))
    logger.propagate = False
    return handlers


def teardown_logging() -> None:
    logger = logging.getLogger("crawler")
    for handler in list(logger.handlers):
        if getattr(handler, _MARK, False):
            logger.removeHandler(handler)
            handler.close()
