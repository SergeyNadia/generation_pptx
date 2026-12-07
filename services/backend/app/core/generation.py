"""Шаги генерации (сценарии 1 и 3): общие для графа LangGraph и Deep Agent (этап 7b).

Каждый шаг — функция над портами и простыми данными (dict), которые можно положить
в чекпоинт: план, слайды, источники, ключи картинок.
"""

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.checks import DeckCheckError, check_deck
from app.core.context import ContextBuilder, SlideContext
from app.core.ingest import DocumentPipeline, IngestReport
from app.core.keys import owner_of, validate_key, version_key
from app.core.output_filter import filter_spec
from app.core.ports import (
    BudgetExceededError,
    FileStore,
    ModelClient,
    ModelServiceError,
    NewVersion,
    Repository,
    RunContext,
    SlideSourceRecord,
    VersionRecord,
)
from app.core.pptx_builder import BuildResult, BuiltSlide, build_presentation
from app.core.prompt_store import PromptStore
from app.core.prompts import plan_messages, slide_messages, slide_variables
from app.core.schemas import Plan, SlideSpec
from app.core.structured import call_structured

PPTX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


class NoUsableDocumentsError(Exception):
    """Сценарий 3: все документы отсеяны Quality Gate."""

    code = "no_usable_documents"


@dataclass(frozen=True)
class GenerationConfig:
    max_slides: int = 20
    json_retries: int = 2
    allowed_link_hosts: frozenset[str] = frozenset()
    plan_context_tokens: int = 2000
    template: Path | None = None


class Generator:
    def __init__(
        self,
        repo: Repository,
        files: FileStore,
        models: ModelClient,
        documents: DocumentPipeline,
        context: ContextBuilder,
        config: GenerationConfig,
        prompts: PromptStore | None = None,
    ) -> None:
        self.repo = repo
        self.files = files
        self.models = models
        self.documents = documents
        self.context = context
        self.config = config
        self.prompts = prompts or PromptStore(models)

    # ---------------------------------------------------------------- сценарий 3: документы

    def ingest(self, ctx: RunContext, job_id: uuid.UUID) -> IngestReport:
        report = self.documents.run(ctx.at("ingest"), job_id)
        if not report.indexed:
            reasons = ", ".join(f"{o.filename}: {o.message}" for o in report.rejected)
            raise NoUsableDocumentsError(f"нет пригодных документов ({reasons or 'пусто'})")
        return report

    # ---------------------------------------------------------------- план

    def plan(
        self, ctx: RunContext, job_id: uuid.UUID, request: str, scenario: str
    ) -> dict[str, Any]:
        chunks_xml = None
        if scenario == "from_docs":
            overview = ContextBuilder(
                self.context.repo,
                self.context.models,
                budget_tokens=self.config.plan_context_tokens,
                top_k=self.context.top_k,
                strategy=self.context.strategy,
            ).build(ctx.at("plan"), job_id, request)
            chunks_xml = overview.render()

        def check(plan: Plan) -> None:
            plan.check_max_slides(self.config.max_slides)

        system = self.prompts.get(ctx, "plan.system", max_slides=self.config.max_slides)
        plan, _ = call_structured(
            self.models,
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
        job_id: uuid.UUID,
        plan_data: dict[str, Any],
        index: int,
        request: str,
        scenario: str,
    ) -> dict[str, Any]:
        plan = Plan.model_validate(plan_data)
        step = ctx.at(f"slide:{index + 1}")
        context: SlideContext | None = None
        if scenario == "from_docs":
            item = plan.slides[index]
            query = " ".join([item.title, *item.points])[:4000]
            context = self.context.build(step, job_id, query)
        allowed = set(context.refs) if context is not None else set()

        def check(spec: SlideSpec) -> None:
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
            self.models,
            step,
            "slide-writer",
            slide_messages(system.text, plan, index, request, chunks_xml),
            SlideSpec,
            self.config.json_retries,
            check,
            system.ref,
        )
        spec = filter_spec(spec, self.config.allowed_link_hosts)
        image_key = self._image(step, spec.image_query) if spec.image_query else None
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

    def _image(self, ctx: RunContext, query: str) -> str | None:
        """Картинка через mcp find_image; любой сбой, кроме бюджета, — слайд без картинки."""
        try:
            found = self.models.call_tool(ctx, "find_image", {"query": query})
        except BudgetExceededError:
            raise
        except ModelServiceError:
            return None
        key = str(found.get("key", ""))
        try:
            validate_key(key, ("images",))
        except ValueError:
            return None
        return key if owner_of(key) == ctx.owner_id else None

    # ---------------------------------------------------------------- сборка и версия

    def assemble(
        self, plan_data: dict[str, Any], slides: list[dict[str, Any]], owner: str
    ) -> BuildResult:
        built = []
        for item in slides:
            image = None
            key = item.get("image_key")
            if key and owner_of(key) == owner:  # картинки только из своего хранилища
                try:
                    image = self.files.get(validate_key(key, ("images",)))
                except (LookupError, ValueError):
                    image = None
            built.append(BuiltSlide(SlideSpec.model_validate(item["spec"]), image))
        return build_presentation(str(plan_data["title"]), built, self.config.template)

    def save(
        self,
        ctx: RunContext,
        job_id: uuid.UUID,
        plan_data: dict[str, Any],
        slides: list[dict[str, Any]],
        result: BuildResult,
    ) -> VersionRecord:
        presentation = self.repo.create_presentation(ctx.owner_id, str(plan_data["title"]))
        version_id = uuid.uuid4()
        key = version_key(ctx.owner_id, presentation.id, version_id)
        self.files.put(key, result.data, PPTX_MEDIA_TYPE)
        try:
            version = self.repo.add_version(
                ctx.owner_id,
                presentation.id,
                NewVersion(
                    file_key=key,
                    id=version_id,
                    job_id=job_id,
                    slide_count=result.slide_count,
                ),
            )
        except Exception:
            self.files.delete(key)
            raise
        sources = [
            SlideSourceRecord(slide_index=number, chunk_id=uuid.UUID(chunk_id), score=float(score))
            for number, item in enumerate(slides, start=1)
            for chunk_id, score in item.get("sources", [])
        ]
        if sources:
            self.repo.add_slide_sources(ctx.owner_id, version.id, sources)
        return version

    def finalize(
        self,
        ctx: RunContext,
        job_id: uuid.UUID,
        plan_data: dict[str, Any],
        slides: list[dict[str, Any]],
    ) -> VersionRecord:
        """Сборка → детерминированные проверки → версия. Общий конец графа и Deep Agent."""
        result = self.assemble(plan_data, slides, ctx.owner_id)
        problems = check_deck(
            result.data,
            len(plan_data["slides"]),
            self.config.max_slides,
            self.config.allowed_link_hosts,
        )
        if problems:
            raise DeckCheckError(problems)
        return self.save(ctx, job_id, plan_data, slides, result)
