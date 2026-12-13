"""Детерминированные проверки готового .pptx (раздел 5.4) — одни для графа, Deep Agent и правки.

Ошибки (версия не создаётся, задача падает с `checks_failed`):
1. Файл открывается python-pptx.
2. Число слайдов равно плану (если план есть) и не больше лимита.
3. Нет пустых слайдов и незаполненных плейсхолдеров.
5. Ссылки только на хосты из белого списка; внешних картинок и других внешних связей нет.

Замечания (версия создаётся, замечания видны в ней):
4. Текст влезает в фигуры (оценка по размеру фигуры и кеглю, см. textfit) и PNG-превью
   построены, не пустые, их столько же, сколько слайдов (проверяет Finisher).
7. Сценарий 3: содержательные слайды привязаны к чанкам (slide_sources).
Проверка 6 (хэши нетронутых слайдов при правке) — в editing.Editor.result.
"""

import io
import zipfile
from urllib.parse import urlsplit

from defusedxml import ElementTree
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn

from mcp_service.decks import textfit
from mcp_service.decks.output_filter import allowed_host

REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class DeckCheckError(Exception):
    code = "checks_failed"

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def check_deck(
    data: bytes,
    expected_slides: int | None,
    max_slides: int = 20,
    allowed_hosts: frozenset[str] = frozenset(),
) -> list[str]:
    problems: list[str] = []
    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as error:
        return [f"файл не открывается: {type(error).__name__}"]
    count = len(prs.slides)
    if count > max_slides:
        problems.append(f"слайдов {count}, допустимо не больше {max_slides}")
    if expected_slides is not None and count != expected_slides:
        problems.append(f"слайдов {count}, а в плане {expected_slides}")
    for number, slide in enumerate(prs.slides, start=1):
        has_text = any(s.has_text_frame and s.text_frame.text.strip() for s in slide.shapes)
        has_object = any(
            s.has_table or s.has_chart or s.shape_type == MSO_SHAPE_TYPE.PICTURE
            for s in slide.shapes
        )
        if not has_text and not has_object:
            problems.append(f"слайд {number} пустой")
        for placeholder in slide.placeholders:
            filled = placeholder.has_text_frame and placeholder.text_frame.text.strip()
            if not filled and not _filled_object(placeholder):
                problems.append(f"слайд {number}: незаполненный плейсхолдер {placeholder.name!r}")
    problems.extend(external_problems(data, allowed_hosts))
    return problems


def external_problems(data: bytes, allowed_hosts: frozenset[str]) -> list[str]:
    """Внешние связи: допустимы только гиперссылки на хосты из белого списка."""
    problems = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if not name.endswith(".rels"):
                continue
            rels = ElementTree.fromstring(archive.read(name))
            for rel in rels.iter(f"{REL_NS}Relationship"):
                if rel.get("TargetMode") != "External":
                    continue
                target = rel.get("Target", "")
                host = (urlsplit(target).hostname or "").lower()
                if rel.get("Type") == RT.HYPERLINK and allowed_host(host, allowed_hosts):
                    continue
                kind = "ссылка" if rel.get("Type") == RT.HYPERLINK else "внешний ресурс"
                problems.append(f"{kind} вне белого списка: {target[:80]} ({name})")
    return problems


def overflow_warnings(data: bytes) -> list[str]:
    prs = Presentation(io.BytesIO(data))
    return [
        f"слайд {number}: текст может не влезать в «{shape.name}»"
        for number, slide in enumerate(prs.slides, start=1)
        for shape in slide.shapes
        if textfit.overflows(shape)
    ]


def strip_external_links(data: bytes, allowed_hosts: frozenset[str]) -> tuple[bytes, int]:
    """Фильтр вывода для чужих файлов (сценарий 2): гиперссылки вне белого списка и внешние
    картинки удаляются. Файл без таких связей возвращается байт в байт."""
    if not external_problems(data, allowed_hosts):
        return data, 0
    prs = Presentation(io.BytesIO(data))
    removed = 0
    for slide in prs.slides:
        part = slide.part
        for rid, rel in list(part.rels.items()):
            if not rel.is_external:
                continue
            host = (urlsplit(rel.target_ref).hostname or "").lower()
            if rel.reltype == RT.HYPERLINK and allowed_host(host, allowed_hosts):
                continue
            for element in list(part._element.iter()):
                if element.get(qn("r:id")) == rid and element.tag.endswith("Click"):
                    element.getparent().remove(element)  # a:hlinkClick / a:hlinkHover
                for attr in (qn("r:link"), qn("r:id"), qn("r:embed")):
                    if element.get(attr) == rid:
                        del element.attrib[attr]
            part.rels.pop(rid)
            removed += 1
    buffer = io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue(), removed


def _filled_object(placeholder: object) -> bool:
    """Плейсхолдер картинки, таблицы или диаграммы считается заполненным, если в нём объект."""
    return any(getattr(placeholder, attr, False) for attr in ("has_chart", "has_table"))
