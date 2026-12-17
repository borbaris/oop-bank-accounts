from __future__ import annotations

import asyncio
import logging
import re
import warnings
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, FeatureNotFound, MarkupResemblesLocatorWarning
from bs4.element import NavigableString, Tag
from soupsieve import SelectorSyntaxError

log = logging.getLogger("crawler.parser")

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

ALLOWED_SCHEMES = ("http", "https")
SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template", "head", "svg", "math"})
_CONTROL_CHARS = re.compile(r"[\t\n\r]")


def empty_page(url: str) -> dict[str, Any]:
    return {
        "url": url,
        "title": None,
        "text": "",
        "links": [],
        "metadata": {"title": None, "description": None, "keywords": []},
        "images": [],
        "headings": [],
        "tables": [],
        "lists": [],
        "warnings": [],
    }


class HTMLParser:
    def __init__(self, *, features: str = "lxml", max_chars: int = 5_000_000, inline_limit: int = 8_000) -> None:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValueError(f"max_chars должен быть целым ≥ 1, получено {max_chars!r}")
        if isinstance(inline_limit, bool) or not isinstance(inline_limit, int) or inline_limit < 0:
            raise ValueError(f"inline_limit должен быть целым ≥ 0, получено {inline_limit!r}")
        self._features = features
        self._max_chars = max_chars
        self._inline_limit = inline_limit

    async def parse_html(self, html: str, url: str) -> dict[str, Any]:
        if not isinstance(html, str):
            raise TypeError(f"html должен быть строкой, получено {type(html).__name__}")
        if not isinstance(url, str):
            raise TypeError(f"url должен быть строкой, получено {type(url).__name__}")
        if len(html) <= self._inline_limit:
            # Маленький документ разбирается за доли миллисекунды — передача в поток стоит дороже
            # самого разбора (бенчмарк: +18% страниц/с). Большие уходят в поток, чтобы не стопорить цикл.
            return self._parse(html, url)
        return await asyncio.to_thread(self._parse, html, url)

    def _parse(self, html: str, url: str) -> dict[str, Any]:
        page = empty_page(url)
        problems: list[str] = page["warnings"]

        def warn(message: str) -> None:
            log.warning("⚠️  %s — %s", url, message)
            problems.append(message)

        if len(html) > self._max_chars:
            warn(f"документ больше {self._max_chars} символов — разобрана только начальная часть")
            html = html[: self._max_chars]
        if not html.strip():
            warn("пустой документ")

        soup = self._make_soup(html, warn)
        is_markup = "<" in html
        if html.strip() and not is_markup:
            warn("в документе нет HTML-тегов — разобран как обычный текст")

        steps: list[tuple[str, Callable[[], Any]]] = [
            ("metadata", lambda: self.extract_metadata(soup)),
            ("text", lambda: self.extract_text(soup)),
            ("links", lambda: self.extract_links(soup, url)),
            ("images", lambda: self.extract_images(soup, url)),
            ("headings", lambda: self.extract_headings(soup)),
            ("tables", lambda: self.extract_tables(soup)),
            ("lists", lambda: self.extract_lists(soup)),
        ]
        for key, step in steps:
            try:
                page[key] = step()
            except Exception as exc:
                warn(f"не удалось извлечь {key}: {type(exc).__name__}: {exc}")

        page["title"] = page["metadata"].get("title")
        if page["title"] is None and is_markup:
            warn("у страницы нет <title>")
        return page

    def _make_soup(self, html: str, warn: Callable[[str], None]) -> BeautifulSoup:
        try:
            return BeautifulSoup(html, self._features)
        except FeatureNotFound:
            warn(f"парсер {self._features!r} не установлен — использую встроенный html.parser")
        except Exception as exc:
            warn(f"{self._features} не справился ({type(exc).__name__}: {exc}) — пробую html.parser")
        try:
            return BeautifulSoup(html, "html.parser")
        except Exception as exc:
            warn(f"HTML не разобрать ({type(exc).__name__}: {exc}) — результат пустой")
            return BeautifulSoup("", "html.parser")

    def extract_links(
        self, soup: BeautifulSoup, base_url: str, *, internal_only: bool = False
    ) -> list[str]:
        base = self._document_base(soup, base_url)
        own_host = urlsplit(base).hostname
        found: dict[str, None] = {}
        for tag in soup.find_all(["a", "area"], href=True):
            link = self._absolute_url(base, tag["href"])
            if link is None:
                continue
            if internal_only and urlsplit(link).hostname != own_host:
                continue
            found[link] = None
        return list(found)

    def extract_text(self, soup: BeautifulSoup, selector: str | None = None) -> str:
        if selector is None:
            roots: list[Tag] = [soup.body or soup]
        else:
            try:
                roots = soup.select(selector)
            except SelectorSyntaxError as exc:
                raise ValueError(f"Некорректный CSS-селектор {selector!r}: {exc}") from None
        return " ".join(chunk for root in roots for chunk in _visible_strings(root))

    def extract_metadata(self, soup: BeautifulSoup) -> dict[str, Any]:
        meta: dict[str, str] = {}
        for tag in soup.find_all("meta"):
            key = str(tag.get("name") or tag.get("property") or "").strip().lower()
            content = tag.get("content")
            if key and isinstance(content, str) and key not in meta:
                meta[key] = _squash(content)

        title = _squash(soup.title.get_text(" ")) if soup.title else ""
        title = title or meta.get("og:title") or None
        description = meta.get("description") or meta.get("og:description") or None
        keywords = [k.strip() for k in meta.get("keywords", "").split(",") if k.strip()]
        return {"title": title, "description": description, "keywords": keywords}

    def extract_images(self, soup: BeautifulSoup, base_url: str) -> list[dict[str, str]]:
        base = self._document_base(soup, base_url)
        images = []
        for img in soup.find_all("img", src=True):
            src = self._absolute_url(base, img["src"])
            if src is not None:
                images.append({"src": src, "alt": _squash(str(img.get("alt") or ""))})
        return images

    def extract_headings(self, soup: BeautifulSoup) -> list[dict[str, Any]]:
        headings = []
        for tag in soup.find_all(["h1", "h2", "h3"]):
            text = " ".join(_visible_strings(tag))
            if text:
                headings.append({"level": int(tag.name[1]), "text": text})
        return headings

    def extract_tables(self, soup: BeautifulSoup) -> list[dict[str, Any]]:
        tables = []
        for table in soup.find_all("table"):
            rows = [
                [" ".join(_visible_strings(cell, skip={"table"})) for cell in tr.find_all(["th", "td"], recursive=False)]
                for tr in table.find_all("tr")
                if tr.find_parent("table") is table
            ]
            header_row = self._header_row(table)
            headers: list[str] = []
            if header_row is not None and rows:
                headers = rows.pop(0)
            tables.append({"headers": headers, "rows": [r for r in rows if any(r)]})
        return tables

    def extract_lists(self, soup: BeautifulSoup) -> list[dict[str, Any]]:
        result = []
        for lst in soup.find_all(["ul", "ol"]):
            items = [
                " ".join(_visible_strings(li, skip={"ul", "ol"}))
                for li in lst.find_all("li", recursive=False)
            ]
            result.append({"type": lst.name, "items": [i for i in items if i]})
        return result

    @staticmethod
    def _header_row(table: Tag) -> Tag | None:
        first = next((tr for tr in table.find_all("tr") if tr.find_parent("table") is table), None)
        if first is None:
            return None
        cells = first.find_all(["th", "td"], recursive=False)
        in_thead = first.find_parent("thead") is not None
        if in_thead or (cells and all(c.name == "th" for c in cells)):
            return first
        return None

    def _document_base(self, soup: BeautifulSoup, page_url: str) -> str:
        base_tag = soup.find("base", href=True)
        if base_tag is not None:
            base = self._absolute_url(page_url, base_tag["href"], keep_fragment=True)
            if base is not None:
                return base
        return page_url

    @staticmethod
    def _absolute_url(base: str, raw: Any, *, keep_fragment: bool = False) -> str | None:
        if not isinstance(raw, str):
            return None
        href = _CONTROL_CHARS.sub("", raw).strip()
        if not href or href.startswith("#"):
            return None
        try:
            parts = urlsplit(urljoin(base, href))
            parts.port
        except ValueError:
            log.debug("пропущена невалидная ссылка %r", raw)
            return None
        if parts.scheme not in ALLOWED_SCHEMES or not parts.hostname:
            return None
        parts = parts._replace(netloc=parts.netloc.lower(), path=parts.path or "/")
        if not keep_fragment:
            parts = parts._replace(fragment="")
        return urlunsplit(parts)


def normalize_url(url: str) -> str | None:
    return HTMLParser._absolute_url(url, url)


def _visible_strings(root: Tag, skip: frozenset[str] | set[str] = frozenset()) -> Iterator[str]:
    skip_tags = SKIP_TEXT_TAGS | skip
    stack = [iter(root.children)]
    while stack:
        child = next(stack[-1], None)
        if child is None:
            stack.pop()
        elif isinstance(child, Tag):
            if child.name not in skip_tags:
                stack.append(iter(child.children))
        elif type(child) is NavigableString:
            text = _squash(child)
            if text:
                yield text


def _squash(text: str) -> str:
    return " ".join(text.split())
