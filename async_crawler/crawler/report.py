from __future__ import annotations

import math
from datetime import datetime
from html import escape
from typing import Any

BAR = 18
ROW = 28
LABEL_W = 190
PLOT_W = 330

STYLE = """
.viz-root { color-scheme: light; --surface-1:#ffffff; --surface-2:#f6f6f6; --grid:#e4e4e4;
  --text-primary:#191919; --text-secondary:#666666; --series-1:#257de0; --wash:rgba(37,125,224,.10); }
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .viz-root { color-scheme: dark; --surface-1:#191919; --surface-2:#232323;
    --grid:#333333; --text-primary:#efefef; --text-secondary:#9c9c9c; --series-1:#338ced; --wash:rgba(51,140,237,.12); }
}
:root[data-theme="dark"] .viz-root { color-scheme: dark; --surface-1:#191919; --surface-2:#232323; --grid:#333333;
  --text-primary:#efefef; --text-secondary:#9c9c9c; --series-1:#338ced; --wash:rgba(51,140,237,.12); }
body { margin:0; }
.viz-root { background:var(--surface-1); color:var(--text-primary); min-height:100vh;
  font:14px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif; padding:32px; box-sizing:border-box; }
h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:16px; margin:0 0 2px; }
.sub { color:var(--text-secondary); margin:0 0 24px; }
.tiles { display:grid; grid-template-columns:repeat(auto-fill, minmax(150px, 1fr)); gap:12px; margin-bottom:28px; }
.tile { background:var(--surface-2); border-radius:8px; padding:12px 14px; }
.tile .v { font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; white-space:nowrap; }
.tile .k { color:var(--text-secondary); font-size:12px; }
.grid2 { display:grid; grid-template-columns:repeat(auto-fit, minmax(600px, 1fr)); gap:8px 40px; }
section { margin-bottom:28px; }
.note { color:var(--text-secondary); font-size:12px; margin:0 0 8px; }
svg text { fill:var(--text-primary); font-size:12px; font-variant-numeric:tabular-nums; }
svg .muted { fill:var(--text-secondary); }
svg .gridline { stroke:var(--grid); stroke-width:1; }
svg .bar, svg .dot { fill:var(--series-1); }
svg .hit:hover + .bar, svg g.row:hover .bar { opacity:.8; }
svg .line { fill:none; stroke:var(--series-1); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }
svg .area { fill:var(--wash); }
svg .ring { fill:var(--surface-1); }
svg .hit { fill:transparent; }
details { margin-top:6px; } summary { cursor:pointer; color:var(--text-secondary); font-size:12px; }
table { border-collapse:collapse; margin-top:6px; font-variant-numeric:tabular-nums; }
th, td { text-align:left; padding:4px 12px 4px 0; border-bottom:1px solid var(--grid); vertical-align:top; }
td.n { text-align:right; } .url { word-break:break-all; }
"""


def render_html_report(summary: dict[str, Any], *, title: str, extra: dict[str, Any]) -> str:
    s = summary
    tiles = [
        ("Обработано страниц", _int(s["total_pages"])),
        ("Успешно", _int(s["successful"])),
        ("Ошибок", _int(s["failed"])),
        ("Заблокировано robots.txt", _int(s["blocked"])),
        ("Доля успешных", f"{s['success_rate'] * 100:.1f}%"),
        ("Скорость", f"{s['pages_per_sec']:.1f} стр/с"),
        ("Время работы", _duration(s["elapsed"])),
        ("Средний ответ", f"{s['avg_response_time'] * 1000:.0f} мс"),
        ("95% ответов быстрее", f"{s['p95_response_time'] * 1000:.0f} мс"),
    ]
    sections = [
        _section("Ход обхода", "Сколько страниц обработано к каждому моменту времени",
                 _line_chart(s["timeline"]), ["Секунда", "Страниц готово"],
                 [(f"{p['t']:.2f}", p["pages"]) for p in s["timeline"]]),
        _bars_section("Статус-коды", "Ответы сервера; «нет ответа» — таймаут или сетевая ошибка",
                      list(s["status_codes"].items()), "Статус"),
        _bars_section("Топ доменов", "Страниц обработано на каждом домене",
                      [(d["domain"], d["pages"]) for d in s["top_domains"]], "Домен"),
        _bars_section("Глубина", "Успешные страницы по глубине от стартовых URL",
                      list(s["depths"].items()), "Глубина"),
        _bars_section("Типы ошибок", "Итоговые ошибки после всех повторов",
                      list(s["error_types"].items()), "Тип"),
        _bars_section("Типы содержимого", "Content-Type успешных ответов",
                      list(s["content_types"].items()), "Content-Type"),
    ]
    period = _period(s.get("started_at"), s.get("finished_at"))
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>{STYLE}</style></head>
<body><main class="viz-root">
<h1>{escape(title)}</h1><p class="sub">{escape(period)}</p>
<div class="tiles">{''.join(f'<div class="tile"><div class="v">{escape(v)}</div><div class="k">{escape(k)}</div></div>'
                            for k, v in tiles)}</div>
<div class="grid2">{''.join(sections)}</div>
{''.join(_extra_section(name, value) for name, value in extra.items())}
</main></body></html>
"""


def _section(title: str, note: str, chart: str, headers: list[str], rows: list[tuple[Any, Any]]) -> str:
    if not rows:
        return f'<section><h2>{escape(title)}</h2><p class="note">Нет данных</p></section>'
    table = "".join(f'<tr><td class="url">{escape(str(a))}</td><td class="n">{escape(str(b))}</td></tr>'
                    for a, b in rows)
    return (f'<section><h2>{escape(title)}</h2><p class="note">{escape(note)}</p>{chart}'
            f'<details><summary>Таблица</summary><table><tr><th>{escape(headers[0])}</th>'
            f'<th>{escape(headers[1])}</th></tr>{table}</table></details></section>')


def _bars_section(title: str, note: str, rows: list[tuple[str, int]], label: str) -> str:
    return _section(title, note, _bar_chart(rows), [label, "Количество"], rows)


def _bar_chart(rows: list[tuple[str, int]]) -> str:
    if not rows:
        return ""
    top = max(n for _, n in rows) or 1
    height = ROW * len(rows) + 8
    parts = [f'<line class="gridline" x1="{LABEL_W}" y1="0" x2="{LABEL_W}" y2="{height - 4}"/>']
    for i, (name, n) in enumerate(rows):
        y = 4 + i * ROW
        w = max(PLOT_W * n / top, 2)
        label = _shorten(str(name), 26)
        parts.append(
            f'<g class="row"><title>{escape(str(name))}: {n}</title>'
            f'<rect class="hit" x="0" y="{y}" width="{LABEL_W + PLOT_W + 60}" height="{ROW - 4}"/>'
            f'<text x="{LABEL_W - 8}" y="{y + BAR - 4}" text-anchor="end">{escape(label)}</text>'
            f'<path class="bar" d="{_rounded_bar(LABEL_W, y, w, BAR)}"/>'
            f'<text x="{LABEL_W + w + 6}" y="{y + BAR - 4}">{_int(n)}</text></g>')
    return (f'<svg role="img" aria-label="Гистограмма" viewBox="0 0 {LABEL_W + PLOT_W + 70} {height}" '
            f'width="{LABEL_W + PLOT_W + 70}" height="{height}">{"".join(parts)}</svg>')


def _line_chart(points: list[dict[str, float]]) -> str:
    if not points:
        return ""
    w, h, left, bottom = 580, 220, 48, 28
    max_t = points[-1]["t"] or 1
    step = max(1, int(_nice_step(max(p["pages"] for p in points) / 4)))
    ticks = [step * k for k in range(math.ceil(max(p["pages"] for p in points) / step) + 1)] or [0, step]
    if len(ticks) < 2:
        ticks.append(step)
    max_p = ticks[-1]
    x = lambda t: left + (w - left - 60) * t / max_t  # noqa: E731
    y = lambda v: (h - bottom) - (h - bottom - 10) * v / max_p  # noqa: E731
    coords = [(x(0), y(0))] + [(x(p["t"]), y(p["pages"])) for p in points]
    line = " ".join(f"{cx:.1f},{cy:.1f}" for cx, cy in coords)
    area = f"{left},{y(0):.1f} {line} {coords[-1][0]:.1f},{y(0):.1f}"
    parts = []
    for value in ticks:
        parts.append(f'<line class="gridline" x1="{left}" x2="{w - 60}" y1="{y(value):.1f}" y2="{y(value):.1f}"/>'
                     f'<text class="muted" x="{left - 6}" y="{y(value) + 4:.1f}" text-anchor="end">{_int(value)}</text>')
    t_step = _nice_step(max_t / 4)
    for k in range(int(max_t / t_step + 1e-9) + 1):
        t = t_step * k
        label = f"{t:g}" if t_step >= 1 else f"{t:.{max(0, -math.floor(math.log10(t_step)))}f}"
        parts.append(f'<text class="muted" x="{x(t):.1f}" y="{h - 8}" text-anchor="middle">{label} с</text>')
    parts.append(f'<polygon class="area" points="{area}"/><polyline class="line" points="{line}"/>')
    for p in points:
        parts.append(f'<circle class="hit" cx="{x(p["t"]):.1f}" cy="{y(p["pages"]):.1f}" r="8">'
                     f'<title>{p["t"]:.2f} с: {p["pages"]} стр.</title></circle>')
    ex, ey = coords[-1]
    parts.append(f'<circle class="ring" cx="{ex:.1f}" cy="{ey:.1f}" r="6"/><circle class="dot" cx="{ex:.1f}" '
                 f'cy="{ey:.1f}" r="4"/><text x="{ex + 10:.1f}" y="{ey + 4:.1f}">{_int(points[-1]["pages"])}</text>')
    return f'<svg role="img" aria-label="Ход обхода" viewBox="0 0 {w} {h}" width="{w}" height="{h}">{"".join(parts)}</svg>'


def _extra_section(name: str, value: Any) -> str:
    if isinstance(value, dict):
        rows = "".join(f'<tr><td>{escape(str(k))}</td><td class="url">{escape(_plain(v))}</td></tr>'
                       for k, v in value.items())
    elif isinstance(value, list):
        rows = "".join(f'<tr><td class="url">{escape(_plain(v))}</td></tr>' for v in value)
    else:
        rows = f"<tr><td>{escape(_plain(value))}</td></tr>"
    body = f"<table>{rows}</table>" if rows else '<p class="note">Пусто</p>'
    return f"<section><h2>{escape(str(name))}</h2>{body}</section>"


def _rounded_bar(x: float, y: float, w: float, h: float, r: float = 4) -> str:
    r = min(r, w / 2, h / 2)
    return (f"M{x:.1f},{y:.1f} H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f} H{x:.1f} Z")


def _nice_step(raw: float) -> float:
    if raw <= 0:
        return 1
    magnitude = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 5, 10):
        if factor * magnitude >= raw - 1e-12:
            return factor * magnitude
    return 10 * magnitude


def _period(started: str | None, finished: str | None) -> str:
    if not started:
        return ""
    start = datetime.fromisoformat(started)
    text = f"{start:%d.%m.%Y %H:%M:%S} UTC"
    if finished:
        text += f" — {datetime.fromisoformat(finished):%H:%M:%S}"
    return text


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(map(str, value))
    return str(value)


def _int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ")


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} с"
    minutes, sec = divmod(int(seconds), 60)
    return f"{minutes} мин {sec} с"
