"""Шаги генерации (сценарии 1 и 3, схема 3.3 A): общие для графа LangGraph и Deep Agent.

Каждый шаг — функция над портами и простыми данными (dict), которые можно положить
в чекпоинт: план, слайды, источники, ключи картинок. Модели — через сервис models,
картинки и сборка .pptx — инструменты mcp (find_image, build_pptx). Файлы llm не читает.
"""

import re
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from pptxgen_contracts.engine_api import DocumentUpdate, JobDocument
from pptxgen_contracts.fake_schema import Hints
from pptxgen_contracts.slides import Plan, SlideSpec
from pptxgen_contracts.storage_keys import InvalidKeyError, owner_of, validate_key, version_key

from llm_engine.core.context import ContextBuilder, SlideContext
from llm_engine.core.ingest import DocumentPipeline, IngestReport
from llm_engine.core.prompt_store import PromptStore
from llm_engine.core.prompts import plan_messages, slide_messages, slide_variables
from llm_engine.core.structured import call_structured
from llm_engine.ports import BudgetExceededError, RunContext, ServiceError, Services

CYRILLIC = re.compile(r"[\u0400-\u04ff]")
MAX_TITLE = 80
MIN_BULLETS = 2
TEXT_OPTIONAL = ("title", "section", "table", "chart")  # у остальных макетов текст обязателен


def slide_problems(spec: SlideSpec, planned: str | None = None) -> list[str]:
    """Смысловые проверки ответа slide-writer: пустые слайды, текст в заголовке, язык запроса
    картинки (банки картинок ищут по-английски)."""
    problems = []
    if len(spec.title) > MAX_TITLE:
        problems.append(
            f"title длиннее {MAX_TITLE} символов: оставь в заголовке только тему, "
            "содержание перенеси в bullets"
        )
    content = spec.layout not in TEXT_OPTIONAL and planned not in ("title", "section")
    if content and len(spec.bullets) < MIN_BULLETS:
        problems.append(
            f"у макета {spec.layout} в bullets нужно 3–6 тезисов, а их {len(spec.bullets)}"
        )
    if spec.table is not None and len(spec.table.rows) < MIN_TABLE_ROWS:
        problems.append(
            f"в таблице {len(spec.table.rows)} строка данных: для сравнения нужно не меньше "
            f"{MIN_TABLE_ROWS}, иначе убери table и напиши тезисы"
        )
    if spec.image_query and CYRILLIC.search(spec.image_query):
        problems.append(
            f"image_query {spec.image_query!r} — на английском языке, 2–4 слова "
            "(банк картинок ищет по-английски)"
        )
    return problems


FILLER_TITLE = re.compile(r"спасибо|благодар|thank|^\s*вопросы\s*\??\s*$", re.IGNORECASE)
FILLER_POINT = re.compile(r"контактн\w* информац|цел[иь] презентации|обратная связь", re.IGNORECASE)


def plan_problems(plan: Plan) -> list[str]:
    """Слайды-заглушки в плане: «Спасибо за внимание», «Цели презентации», «Контакты»."""
    problems = []
    for number, item in enumerate(plan.slides, start=1):
        if FILLER_TITLE.search(item.title):
            problems.append(f"слайд {number} «{item.title}» — заглушка, замени выводами по теме")
        fillers = [p for p in item.points if FILLER_POINT.search(p)]
        if fillers:
            problems.append(f"слайд {number}: пункты-заглушки {fillers} — замени фактами по теме")
    return problems


SUBTITLE_BULLETS = 1  # у титула и разделителя одна строка подзаголовка
MIN_TABLE_ROWS = 2


def has_visual(spec: SlideSpec) -> bool:
    return spec.table is not None or spec.chart is not None or spec.image_query is not None


def tidy(spec: SlideSpec, planned: str) -> SlideSpec:
    """Поправки без повторного вызова модели:
    - титул и разделитель из плана остаются титулом и разделителем, если модель не написала
      содержания (layout она часто не пишет, по умолчанию выходит title_content); а если написала
      тезисы, таблицу или картинку — это обычный слайд: у title и section есть только
      подзаголовок, и 5 тезисов в нём превращаются в мелкий серый текст над заголовком;
    - если все тезисы подпункты (level ≥ 1), уровни сдвигаются к 0 — иначе весь текст с отступом.
    """
    update: dict[str, Any] = {}
    subtitle_only = len(spec.bullets) <= SUBTITLE_BULLETS and not has_visual(spec)
    if planned in ("title", "section") and spec.layout != planned and subtitle_only:
        update["layout"] = planned
    elif spec.layout in ("title", "section") and not subtitle_only:
        update["layout"] = "title_content"
    if spec.bullets:
        shift = min(b.level for b in spec.bullets)
        if shift:
            update["bullets"] = [
                b.model_copy(update={"level": b.level - shift}) for b in spec.bullets
            ]
    return spec.model_copy(update=update) if update else spec


class NoUsableDocumentsError(Exception):
    """Сценарий 3: все документы отсеяны Quality Gate."""

    code = "no_usable_documents"


@dataclass(frozen=True)
class GenerationConfig:
    max_slides: int = 20
    json_retries: int = 2
    plan_context_tokens: int = 2000


class Generator:
    def __init__(
        self,
        services: Services,
        documents: DocumentPipeline,
        context: ContextBuilder,
        config: GenerationConfig,
        prompts: PromptStore | None = None,
    ) -> None:
        self.services = services
        self.documents = documents
        self.context = context
        self.config = config
        self.prompts = prompts or PromptStore(None)

    # ---------------------------------------------------------------- сценарий 3: документы

    def ingest(
        self,
        ctx: RunContext,
        documents: list[JobDocument],
        emit: Callable[[DocumentUpdate], None] | None = None,
    ) -> IngestReport:
        report = self.documents.run(ctx.at("ingest"), documents, emit)
        if not report.indexed:
            reasons = ", ".join(f"{o.filename}: {o.message}" for o in report.rejected)
            raise NoUsableDocumentsError(f"нет пригодных документов ({reasons or 'пусто'})")
        return report

    # ---------------------------------------------------------------- план

    def plan(self, ctx: RunContext, request: str, scenario: str) -> dict[str, Any]:
        chunks_xml = None
        if scenario == "from_docs":
            overview = ContextBuilder(
                self.services,
                budget_tokens=self.config.plan_context_tokens,
                top_k=self.context.top_k,
                strategy=self.context.strategy,
            ).build(ctx.at("plan"), ctx.job_id, request)
            chunks_xml = overview.render()

        requested = Hints(request).slides

        def check(plan: Plan) -> None:
            plan.check_max_slides(self.config.max_slides)
            problems = plan_problems(plan)
            if requested and requested <= self.config.max_slides and len(plan.slides) != requested:
                problems.append(
                    f"в плане {len(plan.slides)} слайдов, а пользователь просил {requested}: "
                    "ровно столько, считая титульный и выводы"
                )
            if problems:
                raise ValueError("; ".join(problems))

        system = self.prompts.get(ctx, "plan.system", max_slides=self.config.max_slides)
        plan, _ = call_structured(
            self.services,
            ctx.at("plan"),
            "orchestrator",
            plan_messages(system.text, request, chunks_xml),
            Plan,
            self.config.json_retries,
            check,
            system.ref,
        )
        return plan.model_dump()

    # ---------------------------------------------------------------- слайд

    def slide(
        self,
        ctx: RunContext,
        plan_data: dict[str, Any],
        index: int,
        request: str,
        scenario: str,
        used_images: Collection[str] = (),
    ) -> dict[str, Any]:
        """Один слайд; used_images — ключи картинок других слайдов (повторять их нельзя)."""
        plan = Plan.model_validate(plan_data)
        step = ctx.at(f"slide:{index + 1}")
        context: SlideContext | None = None
        if scenario == "from_docs":
            item = plan.slides[index]
            query = " ".join([item.title, *item.points])[:4000]
            context = self.context.build(step, ctx.job_id, query)
        allowed = set(context.refs) if context is not None else set()

        planned = plan.slides[index].layout

        def check(spec: SlideSpec) -> None:
            problems = slide_problems(spec, planned)
            if problems:
                raise ValueError("; ".join(problems))
            foreign = [ref for ref in spec.sources if ref not in allowed]
            if foreign:
                raise ValueError(
                    f"sources содержит id, которых нет среди выданных чанков: {foreign[:5]}; "
                    f"допустимы только {sorted(allowed) or 'пустой список'}"
                )

        chunks_xml = context.render() if context else None
        system = self.prompts.get(
            step, "slide-writer.system", **slide_variables(plan, chunks_xml is not None)
        )
        spec, attempts = call_structured(
            self.services,
            step,
            "slide-writer",
            slide_messages(system.text, plan, index, request, chunks_xml),
            SlideSpec,
            self.config.json_retries,
            check,
            system.ref,
        )
        spec = tidy(spec, planned)
        image_key = self._image(step, spec.image_query, used_images) if spec.image_query else None
        sources = []
        if context is not None:
            by_ref = {c.ref: c for c in context.chunks}
            sources = [
                [str(by_ref[r].chunk_id), by_ref[r].score] for r in dict.fromkeys(spec.sources)
            ]
        return {
            "spec": spec.model_dump(),
            "sources": sources,
            "image_key": image_key,
            "attempts": attempts,
        }

    def _image(self, ctx: RunContext, query: str, used: Collection[str] = ()) -> str | None:
        """Картинка через mcp find_image; любой сбой, кроме бюджета и отказа в доступе, —
        слайд без картинки. Картинки других слайдов исключаются: одна фотография на всех
        слайдах — частый результат общих запросов."""
        exclude = sorted({k for k in used if k})
        try:
            found = self.services.call_tool(ctx, "find_image", {"query": query, "exclude": exclude})
        except BudgetExceededError:
            raise
        except ServiceError as error:
            if error.code == "forbidden":
                raise
            return None
        key = str(found.get("key", ""))
        try:
            validate_key(key, ("images",))
        except InvalidKeyError:
            return None
        if owner_of(key) != ctx.owner_id or key in exclude:
            return None
        return key

    # ---------------------------------------------------------------- сборка и версия

    def finalize(
        self,
        ctx: RunContext,
        plan_data: dict[str, Any],
        slides: list[dict[str, Any]],
        presentation_id: uuid.UUID,
        version_id: uuid.UUID,
    ) -> dict[str, Any]:
        """mcp build_pptx: сборка → детерминированные проверки → файл версии в versions/.

        Общий конец графа и Deep Agent. Нарушение проверок — ServiceError(checks_failed),
        версия не создаётся."""
        key = version_key(ctx.owner_id, presentation_id, version_id)
        built = self.services.call_tool(
            ctx.at("build"),
            "build_pptx",
            {
                "key": key,
                "title": str(plan_data["title"]),
                "slides": [
                    {"spec": item["spec"], "image_key": item.get("image_key")} for item in slides
                ],
                "expected_slides": len(plan_data["slides"]),
            },
        )
        if built.get("key") != key:
            raise ServiceError("tool_error", "build_pptx вернул чужой ключ версии")
        return {
            "id": str(version_id),
            "file_key": key,
            "slide_count": int(built.get("slide_count", 0)),
            "warnings": [str(w) for w in built.get("warnings", [])],
            "sources": [
                [number, chunk_id, float(score)]
                for number, item in enumerate(slides, start=1)
                for chunk_id, score in item.get("sources", [])
            ],
        }


def used_image_keys(slides: Collection[dict[str, Any]]) -> list[str]:
    """Ключи картинок уже написанных слайдов: следующему слайду их повторять нельзя."""
    return [str(s["image_key"]) for s in slides if s.get("image_key")]
