"""robots.txt по RFC 9309: группы по User-agent, самое длинное правило побеждает, * и $ в путях."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger("crawler.robots")

MAX_ROBOTS_CHARS = 500 * 1024  # RFC 9309: разбирать хотя бы первые 500 КиБ
FetchText = Callable[[str], Awaitable[tuple[int | None, str | None]]]


class RobotsMode(StrEnum):
    RULES = "rules"
    ALLOW_ALL = "allow_all"        # 4xx: файла нет — можно всё
    DISALLOW_ALL = "disallow_all"  # 5xx, 429 или сеть: сайт недоступен — нельзя ничего


@dataclass(frozen=True, slots=True)
class Rule:
    allow: bool
    path: str
    pattern: re.Pattern[str]

    def matches(self, path: str) -> bool:
        return self.pattern.match(path) is not None


@dataclass(slots=True)
class Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


class RobotsRules:
    """Правила одного сайта."""

    def __init__(self, robots_url: str, mode: RobotsMode, status: int | None,
                 groups: list[Group] | None = None, sitemaps: list[str] | None = None) -> None:
        self.robots_url = robots_url
        self.mode = mode
        self.status = status
        self.groups = groups or []
        self.sitemaps = sitemaps or []
        self.fetched_at = time.monotonic()

    @classmethod
    def parse(cls, text: str, robots_url: str = "", status: int | None = 200) -> RobotsRules:
        groups: list[Group] = []
        sitemaps: list[str] = []
        current: Group | None = None
        last_was_agent = False
        for raw in text[:MAX_ROBOTS_CHARS].splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            name, value = (part.strip() for part in line.split(":", 1))
            name = name.lower()
            if name == "user-agent":
                if current is None or not last_was_agent:
                    current = Group()
                    groups.append(current)
                current.agents.append(product_token(value))
                last_was_agent = True
                continue
            if name == "sitemap":
                sitemaps.append(value)
                continue
            last_was_agent = False
            if current is None:
                continue
            elif name in ("allow", "disallow") and value:
                current.rules.append(Rule(name == "allow", value, _compile(value)))
            elif name == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    log.debug("непонятный Crawl-delay %r в %s", value, robots_url)
                else:
                    if math.isfinite(delay) and delay >= 0 and current.crawl_delay is None:
                        current.crawl_delay = delay
        return cls(robots_url, RobotsMode.RULES, status, groups, sitemaps)

    def can_fetch(self, url: str, user_agent: str = "*") -> bool:
        path = _path_of(url)
        if path == "/robots.txt" or self.mode is RobotsMode.ALLOW_ALL:
            return True
        if self.mode is RobotsMode.DISALLOW_ALL:
            return False
        best: Rule | None = None
        for rule in self._rules_for(user_agent):
            if rule.matches(path) and (best is None or (len(rule.path), rule.allow) > (len(best.path), best.allow)):
                best = rule
        return best is None or best.allow

    def crawl_delay(self, user_agent: str = "*") -> float:
        for group in self._groups_for(user_agent):
            if group.crawl_delay is not None:
                return group.crawl_delay
        return 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "robots_url": self.robots_url,
            "status": self.status,
            "mode": self.mode.value,
            "groups": [
                {
                    "user_agents": list(g.agents),
                    "allow": [r.path for r in g.rules if r.allow],
                    "disallow": [r.path for r in g.rules if not r.allow],
                    "crawl_delay": g.crawl_delay,
                }
                for g in self.groups
            ],
            "sitemaps": list(self.sitemaps),
        }

    def _groups_for(self, user_agent: str) -> list[Group]:
        token = product_token(user_agent)
        own = [g for g in self.groups if token != "*" and token in g.agents]
        return own or [g for g in self.groups if "*" in g.agents]

    def _rules_for(self, user_agent: str) -> list[Rule]:
        return [rule for group in self._groups_for(user_agent) for rule in group.rules]


class RobotsParser:
    def __init__(self, fetch_text: FetchText | None = None, *, user_agent: str = "AsyncCrawler",
                 cache_ttl: float = 3600.0, unreachable_ttl: float = 60.0, timeout: float = 10.0) -> None:
        if isinstance(cache_ttl, bool) or not isinstance(cache_ttl, (int, float)) or cache_ttl < 0:
            raise ValueError(f"cache_ttl должен быть числом ≥ 0, получено {cache_ttl!r}")
        self._fetch_text = fetch_text or self._download
        self._user_agent = user_agent
        self._cache_ttl = cache_ttl
        self._unreachable_ttl = min(unreachable_ttl, cache_ttl)
        self._timeout = timeout
        self._cache: dict[str, RobotsRules] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def fetch_robots(self, base_url: str) -> dict[str, Any]:
        return (await self.load(base_url)).to_dict()

    async def load(self, base_url: str) -> RobotsRules:
        origin = origin_of(base_url)
        async with self._locks.setdefault(origin, asyncio.Lock()):
            rules = self._cache.get(origin)
            if rules is None or time.monotonic() - rules.fetched_at > self._ttl(rules):
                rules = self._cache[origin] = await self._fetch_rules(origin)
        return rules

    def _ttl(self, rules: RobotsRules) -> float:
        return self._unreachable_ttl if rules.mode is RobotsMode.DISALLOW_ALL else self._cache_ttl

    def can_fetch(self, url: str, user_agent: str = "*") -> bool:
        return self._cached(url).can_fetch(url, user_agent)

    def get_crawl_delay(self, user_agent: str = "*", *, url: str) -> float:
        return self._cached(url).crawl_delay(user_agent)

    @property
    def cached_sites(self) -> list[str]:
        return list(self._cache)

    def _cached(self, url: str) -> RobotsRules:
        rules = self._cache.get(origin_of(url))
        if rules is None:
            raise LookupError(f"robots.txt для {origin_of(url)} не загружен: сначала await fetch_robots()")
        return rules

    async def _fetch_rules(self, origin: str) -> RobotsRules:
        robots_url = origin + "/robots.txt"
        status, text = await self._fetch_text(robots_url)
        if status is not None and 200 <= status < 300:
            rules = RobotsRules.parse(text or "", robots_url, status)
            log.info("🤖 %s — групп %d, правил %d", robots_url, len(rules.groups),
                     sum(len(g.rules) for g in rules.groups))
            return rules
        if status is not None and 400 <= status < 500 and status != 429:
            log.info("🤖 %s — %d, ограничений нет", robots_url, status)
            return RobotsRules(robots_url, RobotsMode.ALLOW_ALL, status)
        log.warning("🤖 %s недоступен (%s) — сайт считается закрытым целиком", robots_url, status or "сеть")
        return RobotsRules(robots_url, RobotsMode.DISALLOW_ALL, status)

    async def _download(self, url: str) -> tuple[int | None, str | None]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self._timeout),
                                             headers={"User-Agent": self._user_agent}) as session:
                async with session.get(url) as response:
                    return response.status, await response.text(errors="replace")
        except (aiohttp.ClientError, TimeoutError) as exc:
            log.warning("🤖 %s — %s: %s", url, type(exc).__name__, exc)
            return None, None


def product_token(user_agent: str) -> str:
    value = user_agent.strip()
    if value.startswith("*"):
        return "*"
    match = re.match(r"[A-Za-z_-]+", value)
    return (match.group() if match else value).lower()


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"нужен http(s) URL, получено {url!r}")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _path_of(url: str) -> str:
    parts = urlsplit(url)
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def _compile(path: str) -> re.Pattern[str]:
    anchored = path.endswith("$")
    body = path[:-1] if anchored else path
    return re.compile(".*".join(re.escape(part) for part in body.split("*")) + ("$" if anchored else ""))
