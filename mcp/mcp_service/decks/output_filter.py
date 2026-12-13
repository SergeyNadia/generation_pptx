"""Фильтр вывода (раздел 5.3, шаг 4): что модель написала, ещё не значит, что это попадёт в файл.

- Ссылки: только хосты из белого списка (ALLOWED_LINK_HOSTS); остальные заменяются пометкой.
  Гиперссылок builder не создаёт вовсе — ссылка остаётся текстом.
- Удалённые картинки не рендерим: картинка попадает в файл только из своего хранилища
  (`images/<owner>/…`, её скачал и проверил mcp `find_image`).
- Управляющие символы удаляются: их не допускает XML внутри .pptx.
"""

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from pptxgen_contracts.slides import SlideSpec

REMOVED_LINK = "[ссылка удалена]"
_URL = re.compile(r"(?i)\b(?:https?://|ftp://|www\.)[^\s<>\"'«»]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f￾￿]")


def _host(url: str) -> str:
    candidate = url if "://" in url else f"http://{url}"
    try:
        return (urlsplit(candidate).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def allowed_host(host: str, allowed: Iterable[str]) -> bool:
    return any(host == a or host.endswith(f".{a}") for a in allowed if a)


def filter_text(text: str, allowed_hosts: frozenset[str]) -> str:
    cleaned = _CONTROL.sub("", text)

    def replace(match: re.Match[str]) -> str:
        url = match.group(0).rstrip(".,;:!?)")
        tail = match.group(0)[len(url) :]
        return (url if allowed_host(_host(url), allowed_hosts) else REMOVED_LINK) + tail

    return _URL.sub(replace, cleaned)


def filter_spec(spec: SlideSpec, allowed_hosts: frozenset[str]) -> SlideSpec:
    def f(value: str) -> str:
        return filter_text(value, allowed_hosts)

    data = spec.model_dump()
    data["title"] = f(spec.title) or "Слайд"
    data["notes"] = f(spec.notes)
    data["bullets"] = [{**b, "text": f(b["text"]) or "—"} for b in data["bullets"]]
    if spec.table is not None:
        data["table"] = {
            "columns": [f(c) for c in spec.table.columns],
            "rows": [[f(cell) for cell in row] for row in spec.table.rows],
        }
    if spec.chart is not None:
        data["chart"]["categories"] = [f(c) for c in spec.chart.categories]
        for series in data["chart"]["series"]:
            series["name"] = f(series["name"]) or "Ряд"
    return SlideSpec.model_validate(data)


def has_links(text: str) -> bool:
    return bool(_URL.search(text))
