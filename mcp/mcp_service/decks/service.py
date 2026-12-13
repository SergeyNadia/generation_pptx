"""Операции над .pptx для инструментов mcp: build_pptx, inspect_pptx, edit_pptx, check_pptx.

Чистые функции над байтами (без хранилища и сети), чтобы их можно было проверить отдельно:
- build_deck — сборка из SlideSpec (python-pptx), фильтр вывода и детерминированные проверки
  до записи версии (схема 3.3 A);
- inspect_deck — копия загруженного .pptx без внешних связей, структура слайдов и хэши XML
  (схема 3.3 B, шаги 1–3);
- edit_deck — операции Editor-агента к копии: фильтр нового текста, применение, сверка
  хэшей нетронутых слайдов и числа слайдов, детерминированные проверки (схема 3.3 B);
- report — проверки готовой версии и её PNG-превью (схема 3.5, check_pptx).
"""

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image
from pptx import Presentation
from pptxgen_contracts.slides import EditPlan, ReplaceImage, SlideSpec

from mcp_service.decks.builder import BuiltSlide, build_presentation
from mcp_service.decks.checks import (
    DeckCheckError,
    check_deck,
    overflow_warnings,
    strip_external_links,
)
from mcp_service.decks.editing import EditResult, apply_plan, dry_run, slide_digest, structure
from mcp_service.decks.output_filter import filter_spec, filter_text

PPTX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@dataclass(frozen=True)
class DeckConfig:
    max_slides: int = 20
    allowed_hosts: frozenset[str] = frozenset()
    template: Path | None = None


@dataclass
class BuiltDeck:
    data: bytes
    slide_count: int
    warnings: list[str] = field(default_factory=list)


@dataclass
class InspectedDeck:
    data: bytes  # копия без внешних связей вне белого списка (байт в байт, если их не было)
    removed_links: int
    slide_count: int
    slide_hashes: list[str]
    structure: list[dict[str, Any]]


def build_deck(
    title: str,
    slides: Sequence[tuple[SlideSpec, bytes | None]],
    expected_slides: int | None,
    config: DeckConfig,
) -> BuiltDeck:
    """SlideSpec → .pptx. Нарушение проверок — DeckCheckError (версия не создаётся)."""
    built = [BuiltSlide(filter_spec(spec, config.allowed_hosts), image) for spec, image in slides]
    result = build_presentation(title, built, config.template)
    problems = check_deck(result.data, expected_slides, config.max_slides, config.allowed_hosts)
    if problems:
        raise DeckCheckError(problems)
    return BuiltDeck(result.data, result.slide_count, list(result.warnings))


def inspect_deck(data: bytes, config: DeckConfig) -> InspectedDeck:
    clean, removed = strip_external_links(data, config.allowed_hosts)
    slides = list(Presentation(io.BytesIO(clean)).slides)
    return InspectedDeck(
        data=clean,
        removed_links=removed,
        slide_count=len(slides),
        slide_hashes=[slide_digest(s) for s in slides],
        structure=structure(clean),
    )


def filter_plan(plan: EditPlan, allowed: frozenset[str]) -> EditPlan:
    """Фильтр вывода для нового текста операций (ссылки по белому списку, управляющие символы)."""
    data = plan.model_dump()
    for op in data["operations"]:
        if op["op"] == "replace_text":
            op["replace"] = filter_text(op["replace"], allowed)
        elif op["op"] == "set_notes":
            op["notes"] = filter_text(op["notes"], allowed)
        elif op["op"] == "add_slide":
            op["spec"] = filter_spec(SlideSpec.model_validate(op["spec"]), allowed).model_dump()
        elif op["op"] == "update_table":
            table = op["table"]
            table["columns"] = [filter_text(c, allowed) for c in table["columns"]]
            table["rows"] = [[filter_text(c, allowed) for c in row] for row in table["rows"]]
        elif op["op"] == "update_chart":
            chart = op["chart"]
            chart["categories"] = [filter_text(c, allowed) for c in chart["categories"]]
    return EditPlan.model_validate(data)


def image_queries(plan: EditPlan) -> list[str]:
    return list(
        dict.fromkeys(op.image_query for op in plan.operations if isinstance(op, ReplaceImage))
    )


def check_plan(data: bytes, plan: EditPlan) -> None:
    """Пробное применение без картинок и без сохранения: EditError с причиной для повтора."""
    dry_run(data, plan)


def edit_deck(
    data: bytes, plan: EditPlan, images: Mapping[str, bytes], config: DeckConfig
) -> EditResult:
    plan = filter_plan(plan, config.allowed_hosts)
    result = apply_plan(data, plan, images.get)
    problems = check_deck(result.data, None, config.max_slides, config.allowed_hosts)
    if problems:
        raise DeckCheckError(problems)
    return result


def is_blank(png: bytes) -> bool:
    """Пустой кадр: все пиксели одного цвета (рендер не нарисовал содержимое)."""
    with Image.open(io.BytesIO(png)) as image:
        extrema = image.convert("L").getextrema()
    return bool(extrema[0] == extrema[1])


def report(data: bytes, previews: Sequence[bytes]) -> list[str]:
    """Замечания к готовой версии: текст может не влезать, PNG не построены или пустые."""
    warnings = overflow_warnings(data)
    slides = len(Presentation(io.BytesIO(data)).slides)
    if not previews:
        warnings.append("превью не построены")
        return warnings
    if len(previews) != slides:
        warnings.append(f"превью: {len(previews)} PNG на {slides} слайдов")
    blank = [n for n, png in enumerate(previews, start=1) if is_blank(png)]
    if blank:
        warnings.append(f"пустые PNG-превью слайдов: {blank}")
    return warnings
