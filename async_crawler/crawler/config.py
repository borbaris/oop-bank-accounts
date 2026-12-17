"""Конфигурация краулера из YAML или JSON. Каждый раздел — dataclass; лишние ключи и неверные типы
дают ConfigError с путём до поля (например, «limits.max_pages»), а не тихо игнорируются."""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

STORAGE_FORMATS = ("json", "jsonl", "csv", "sqlite")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(ValueError):
    pass


@dataclass
class StartConfig:
    urls: list[str] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)
    discover_sitemaps: bool = False
    max_sitemap_urls: int = 10_000


@dataclass
class LimitsConfig:
    max_pages: int = 100
    max_depth: int = 2
    max_concurrent: int = 10
    max_per_domain: int | None = None


@dataclass
class HttpConfig:
    user_agent: str | list[str] = "AsyncCrawler/1.0"
    connect_timeout: float = 5.0
    read_timeout: float = 10.0
    total_timeout: float = 30.0
    proxy: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)


@dataclass
class PolitenessConfig:
    respect_robots: bool = True
    rate_limit: float | None = None   # запросов в секунду (на домен, если per_domain)
    per_domain: bool = True
    min_delay: float = 0.0
    jitter: float = 0.0


@dataclass
class RetryConfig:
    max_retries: int = 2
    backoff_factor: float = 2.0
    base_delay: float = 0.5
    max_delay: float = 30.0
    timeout_factor: float = 1.5


@dataclass
class CircuitBreakerConfig:
    enabled: bool = False
    failure_threshold: float = 0.5
    min_requests: int = 5
    window: float = 30.0
    recovery_time: float = 30.0


@dataclass
class FiltersConfig:
    same_domain_only: bool = True
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)


@dataclass
class StorageConfig:
    format: str
    path: str
    batch_size: int = 50
    encoding: str = "utf-8"      # только для csv
    delimiter: str = ","         # только для csv
    indent: int | None = 2       # только для json


@dataclass
class LoggingConfig:
    level: str = "INFO"              # что пишется в файл
    console_level: str = "WARNING"   # что видно в консоли
    file: str | None = None
    max_bytes: int = 5_000_000       # ротация: новый файл после стольких байт
    backup_count: int = 3            # сколько старых файлов хранить
    json: bool = False               # строки лога в файле — JSON-объекты


@dataclass
class ReportConfig:
    html: str | None = None
    json: str | None = None


@dataclass
class ProgressConfig:
    enabled: bool = True
    interval: float = 1.0


@dataclass
class CrawlerConfig:
    start: StartConfig = field(default_factory=StartConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    politeness: PolitenessConfig = field(default_factory=PolitenessConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    circuit_breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    filters: FiltersConfig = field(default_factory=FiltersConfig)
    storage: list[StorageConfig] = field(default_factory=list)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    progress: ProgressConfig = field(default_factory=ProgressConfig)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: str | Path | None = None) -> CrawlerConfig:
        config = _build(cls, data, "")
        config.validate()
        if base_dir is not None:
            config._resolve_paths(Path(base_dir))
        return config

    @classmethod
    def load(cls, path: str | Path) -> CrawlerConfig:
        path = Path(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"не удалось прочитать конфиг {path}: {exc}") from exc
        try:
            data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
        except (json.JSONDecodeError, yaml.YAMLError) as exc:
            raise ConfigError(f"{path}: синтаксическая ошибка: {exc}") from exc
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: на верхнем уровне должен быть словарь разделов")
        return cls.from_dict(data, base_dir=path.parent)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def validate(self) -> None:
        checks = [
            (self.limits.max_pages >= 1, "limits.max_pages должен быть ≥ 1"),
            (self.limits.max_depth >= 0, "limits.max_depth должен быть ≥ 0"),
            (self.limits.max_concurrent >= 1, "limits.max_concurrent должен быть ≥ 1"),
            (self.limits.max_per_domain is None or self.limits.max_per_domain >= 1,
             "limits.max_per_domain должен быть ≥ 1"),
            (self.politeness.rate_limit is None or self.politeness.rate_limit > 0,
             "politeness.rate_limit должен быть > 0 (или null — без ограничения)"),
            (self.retry.max_retries >= 0, "retry.max_retries должен быть ≥ 0"),
            (self.logging.level.upper() in LOG_LEVELS, f"logging.level — один из {', '.join(LOG_LEVELS)}"),
            (self.logging.console_level.upper() in LOG_LEVELS,
             f"logging.console_level — один из {', '.join(LOG_LEVELS)}"),
            (self.progress.interval > 0, "progress.interval должен быть > 0"),
        ]
        for i, storage in enumerate(self.storage):
            checks.append((storage.format in STORAGE_FORMATS,
                           f"storage[{i}].format — один из {', '.join(STORAGE_FORMATS)}, а не {storage.format!r}"))
            checks.append((storage.batch_size >= 1, f"storage[{i}].batch_size должен быть ≥ 1"))
        for ok, message in checks:
            if not ok:
                raise ConfigError(message)

    def _resolve_paths(self, base: Path) -> None:
        def resolve(value: str | None) -> str | None:
            return None if value is None else str(base / value) if not Path(value).is_absolute() else value

        for storage in self.storage:
            storage.path = resolve(storage.path) or storage.path
        self.logging.file = resolve(self.logging.file)
        self.report.html = resolve(self.report.html)
        self.report.json = resolve(self.report.json)


def storage_for_output(path: str) -> StorageConfig:
    """--output results.json → формат по расширению файла."""
    suffix = Path(path).suffix.lower()
    formats = {".json": "json", ".jsonl": "jsonl", ".csv": "csv", ".db": "sqlite", ".sqlite": "sqlite",
               ".sqlite3": "sqlite"}
    if suffix not in formats:
        raise ConfigError(f"не понимаю формат {path!r}: нужен .json, .jsonl, .csv, .db или .sqlite")
    return StorageConfig(format=formats[suffix], path=path)


def _build(cls: type, data: Any, where: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"{where or 'конфиг'}: ожидался словарь, получено {type(data).__name__}")
    hints = typing.get_type_hints(cls)
    fields = {f.name: f for f in dataclasses.fields(cls)}
    unknown = set(data) - set(fields)
    if unknown:
        known = ", ".join(fields)
        raise ConfigError(f"{where or 'конфиг'}: неизвестные ключи {', '.join(sorted(unknown))} (есть: {known})")
    missing = [name for name, f in fields.items() if name not in data and f.default is dataclasses.MISSING
               and f.default_factory is dataclasses.MISSING]
    if missing:
        raise ConfigError(f"{where or 'конфиг'}: не хватает ключей {', '.join(missing)}")
    values = {name: _convert(hints[name], value, f"{where}.{name}" if where else name) for name, value in data.items()}
    return cls(**values)


def _convert(hint: Any, value: Any, where: str) -> Any:
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        options = typing.get_args(hint)
        if value is None and type(None) in options:
            return None
        errors = []
        for option in options:
            if option is type(None):
                continue
            try:
                return _convert(option, value, where)
            except ConfigError as exc:
                errors.append(str(exc))
        raise ConfigError(errors[0] if len(errors) == 1 else f"{where}: неподходящее значение {value!r}")
    if dataclasses.is_dataclass(hint):
        return _build(hint, value, where)
    if origin is list:
        if not isinstance(value, list):
            raise ConfigError(f"{where}: ожидался список, получено {value!r}")
        (item,) = typing.get_args(hint)
        return [_convert(item, v, f"{where}[{i}]") for i, v in enumerate(value)]
    if origin is dict:
        if not isinstance(value, dict):
            raise ConfigError(f"{where}: ожидался словарь, получено {value!r}")
        return {str(k): _convert(typing.get_args(hint)[1], v, f"{where}.{k}") for k, v in value.items()}
    if hint is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: ожидалось true/false, получено {value!r}")
        return value
    if hint is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: ожидалось целое число, получено {value!r}")
        return value
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}: ожидалось число, получено {value!r}")
        return float(value)
    if hint is str:
        if not isinstance(value, str):
            raise ConfigError(f"{where}: ожидалась строка, получено {value!r}")
        return value
    raise ConfigError(f"{where}: неподдерживаемый тип {hint}")
