from __future__ import annotations

import asyncio
import logging
import re
import zlib
from collections.abc import Awaitable, Callable
from typing import Literal

import aiohttp
from lxml import etree

from .parser import normalize_url
from .robots import RobotsParser, origin_of

log = logging.getLogger("crawler.sitemap")

FetchText = Callable[[str], Awaitable[str | None]]
MAX_SITEMAP_BYTES = 50 * 1024 * 1024
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=False)


class SitemapError(ValueError):
    pass


def parse_sitemap(text: str) -> tuple[Literal["urlset", "index"], list[str]]:
    stripped = text.lstrip("﻿ \t\r\n")
    if not stripped.startswith("<"):
        urls = [line.strip() for line in stripped.splitlines() if line.strip().startswith(("http://", "https://"))]
        if not urls:
            raise SitemapError("ни XML, ни списка URL")
        return "urlset", urls
    try:
        root = etree.fromstring(_XML_DECLARATION.sub("", stripped, count=1), parser=_SAFE_PARSER)
    except etree.XMLSyntaxError as exc:
        raise SitemapError(f"битый XML: {exc}") from exc
    kind = etree.QName(root).localname
    child = {"urlset": "url", "sitemapindex": "sitemap"}.get(kind)
    if child is None:
        raise SitemapError(f"корневой тег <{kind}> — это не sitemap")
    locs = [
        (loc.text or "").strip()
        for item in root if isinstance(item.tag, str) and etree.QName(item).localname == child
        for loc in item if isinstance(loc.tag, str) and etree.QName(loc).localname == "loc"
    ]
    return ("urlset" if kind == "urlset" else "index"), [loc for loc in locs if loc]


class SitemapParser:
    def __init__(self, fetch_text: FetchText | None = None, *, max_depth: int = 3, max_urls: int = 50_000,
                 max_sitemaps: int = 100, user_agent: str = "AsyncCrawler", timeout: float = 20.0) -> None:
        for name, value in (("max_depth", max_depth), ("max_urls", max_urls), ("max_sitemaps", max_sitemaps)):
            if isinstance(value, bool) or not isinstance(value, int) or value < (0 if name == "max_depth" else 1):
                raise ValueError(f"{name} — неверное значение {value!r}")
        self._fetch_text = fetch_text
        self.max_depth = max_depth
        self.max_urls = max_urls
        self.max_sitemaps = max_sitemaps
        self._user_agent = user_agent
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self.sitemaps_read: list[str] = []
        self.problems: dict[str, str] = {}

    async def fetch_sitemap(self, sitemap_url: str) -> list[str]:
        self.sitemaps_read, self.problems = [], {}
        found: dict[str, None] = {}
        seen: set[str] = set()
        if self._fetch_text is None:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self._timeout),
                                             headers={"User-Agent": self._user_agent}) as session:
                self._session = session
                try:
                    await self._walk(sitemap_url, 0, found, seen)
                finally:
                    self._session = None
        else:
            await self._walk(sitemap_url, 0, found, seen)
        log.info("🗺️  %s — %d URL из %d sitemap", sitemap_url, len(found), len(self.sitemaps_read))
        return list(found)

    async def discover(self, site_url: str, robots: RobotsParser | None = None) -> list[str]:
        origin = origin_of(site_url)
        if robots is not None:
            sitemaps = (await robots.load(site_url)).sitemaps
            if sitemaps:
                return list(dict.fromkeys(sitemaps))
        return [origin + "/sitemap.xml"]

    async def _walk(self, url: str, depth: int, found: dict[str, None], seen: set[str]) -> None:
        key = normalize_url(url)
        if key is None:
            self.problems[url] = "не http(s) URL"
            return
        if key in seen or len(found) >= self.max_urls:
            return
        if len(seen) >= self.max_sitemaps:
            self.problems[url] = f"больше {self.max_sitemaps} sitemap — остальные пропущены"
            return
        seen.add(key)

        text = await self._download(key)
        if text is None:
            return
        try:
            kind, locs = parse_sitemap(text)
        except SitemapError as exc:
            self._problem(key, str(exc))
            return
        self.sitemaps_read.append(key)

        if kind == "index":
            if depth >= self.max_depth:
                self._problem(key, f"вложенность индексов глубже {self.max_depth} — не раскрываем")
                return
            await asyncio.gather(*(self._walk(loc, depth + 1, found, seen) for loc in locs))
            return
        for loc in locs:
            normalized = normalize_url(loc)
            if normalized is not None and len(found) < self.max_urls:
                found.setdefault(normalized, None)

    async def _download(self, url: str) -> str | None:
        try:
            if self._fetch_text is not None:
                text = await self._fetch_text(url)
            else:
                text = await self._download_direct(url)
        except Exception as exc:
            self._problem(url, f"{type(exc).__name__}: {exc}")
            return None
        if text is None:
            self._problem(url, "не удалось скачать")
        return text

    async def _download_direct(self, url: str) -> str | None:
        assert self._session is not None
        async with self._session.get(url) as response:
            if response.status != 200:
                self._problem(url, f"HTTP {response.status}")
                return None
            raw = await response.content.read(MAX_SITEMAP_BYTES + 1)
        if len(raw) > MAX_SITEMAP_BYTES:
            raise SitemapError("файл больше 50 МБ")
        if raw[:2] == b"\x1f\x8b":
            raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, MAX_SITEMAP_BYTES + 1)
            if len(raw) > MAX_SITEMAP_BYTES:
                raise SitemapError("распакованный файл больше 50 МБ")
        return raw.decode("utf-8", errors="replace")

    def _problem(self, url: str, message: str) -> None:
        self.problems.setdefault(url, message)
        log.warning("🗺️  %s — %s", url, message)
