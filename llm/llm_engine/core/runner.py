"""Выполнение задачи в llm (разделы 4.4, 4.7; уровень 2): этапы, лимиты, чекпоинты, итог.

Задача приходит от backend (POST /v1/jobs). llm шлёт события в ответ: этапы, итоги Quality Gate
по документам и в конце result (ключи версий и PNG, slide_sources, расход) или error с кодом:
budget_exceeded, invalid_json, no_usable_documents, recursion_limit, timeout, checks_failed,
verification_failed, edit_failed, коды models и mcp (models_unavailable, forbidden …),
internal_error. Повторный запуск той же задачи продолжает граф с последнего чекпоинта
(thread_id = id задачи, база checkpoints).
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from langgraph.errors import GraphRecursionError
from pptxgen_contracts.engine_api import (
    JobError,
    JobEvent,
    JobRequest,
    JobResult,
    SlideSourceOut,
    UsageOut,
    VersionOut,
)

from llm_engine.core.agent import AgentEngine, AgentIncompleteError
from llm_engine.core.edit_service import EditService, EditTarget, NoSourceError
from llm_engine.core.events import JobEvents
from llm_engine.core.finish import Finisher
from llm_engine.core.generation import Generator, NoUsableDocumentsError
from llm_engine.core.graph import GenerationState, JobTimeoutError, build_graph
from llm_engine.core.structured import StructuredOutputError
from llm_engine.ports import BudgetExceededError, RunContext, ServiceError, Services

log = logging.getLogger("pptxgen.llm.runner")
ERROR_TEXT = {
    "budget_exceeded": "исчерпан бюджет запроса",
    "invalid_json": "модель не вернула корректный ответ после повторов",
    "no_usable_documents": "ни один документ не прошёл проверку качества",
    "recursion_limit": "превышен лимит шагов",
    "timeout": "превышено время выполнения задачи",
    "checks_failed": "презентация не прошла проверки",
    "agent_incomplete": "агент не довёл работу до сохранения",
    "verification_failed": "правка задела слайды, которые не должна была менять",
    "no_source": "нет презентации для изменения",
    "edit_failed": "правку не удалось применить",
    "internal_error": "внутренняя ошибка",
}


@dataclass(frozen=True)
class RunnerConfig:
    recursion_limit: int = 60
    recursion_limit_edit: int = 30
    job_timeout_s: float = 600.0


class JobRunner:
    def __init__(
        self,
        services: Services,
        generator: Generator,
        config: RunnerConfig,
        checkpointer: Any = None,
        agent: AgentEngine | None = None,
        editor: EditService | None = None,
        finisher: Finisher | None = None,
    ) -> None:
        self.services = services
        self.generator = generator
        self.config = config
        self.checkpointer = checkpointer
        self.agent = agent
        self.editor = editor
        self.finisher = finisher

    def run(self, ctx: RunContext, job: JobRequest, sink: Callable[[JobEvent], None]) -> JobEvent:
        """Выполняет задачу; события — в sink. Возвращает последнее событие (result | error)."""
        events = JobEvents(sink)
        deadline = time.monotonic() + self.config.job_timeout_s
        try:
            result = self._run(ctx, job, deadline, events)
        except Exception as error:  # всё превращается в понятную причину в задаче
            code = error_code(error)
            if code == "internal_error":
                log.exception("задача %s: внутренняя ошибка", ctx.job_id)
            else:
                log.warning("задача %s (run %s): %s — %s", ctx.job_id, ctx.run_id, code, error)
            final = JobEvent(
                type="error",
                error=JobError(code=code, message=error_message(code, error)),
                usage=self._usage(ctx),
            )
        else:
            final = JobEvent(type="result", result=result, usage=self._usage(ctx))
        sink(final)
        return final

    def _run(
        self, ctx: RunContext, job: JobRequest, deadline: float, events: JobEvents
    ) -> JobResult:
        sources: list[list[Any]] = []
        if job.scenario == "edit":
            if self.editor is None:
                raise NoSourceError("сценарий изменения не настроен")
            events.stage("edit")
            target = EditTarget(
                job.presentation_id,
                job.version_id,
                job.source_key,
                job.source_version_id,
                job.parent_version_id,
            )
            versions = self.editor.run(ctx, target, job.request_text, deadline)
            title = job.title or "Презентация"
        elif job.engine == "agent":
            if self.agent is None:
                raise AgentIncompleteError("режим Deep Agent не настроен")
            version, work = self.agent.run(
                ctx,
                job.request_text,
                job.scenario,
                deadline,
                (job.presentation_id, job.version_id),
                job.documents,
                events,
            )
            versions, sources = [version], list(version.get("sources", []))
            title = str((work.plan or {}).get("title") or job.title or "Презентация")
        else:
            state = self._run_graph(ctx, job, deadline, events)
            version = state["version"]
            versions, sources = [version], list(version.get("sources", []))
            title = str(state["plan"]["title"])
        if self.finisher is not None:
            events.stage("render")
            versions[-1] = self.finisher.finish(ctx, versions[-1], job.scenario, sources)
        return JobResult(
            presentation_id=job.presentation_id,
            title=title[:120],
            versions=[VersionOut.model_validate(v) for v in versions],
            slide_sources=[
                SlideSourceOut(slide_index=int(n), chunk_id=uuid.UUID(str(c)), score=float(s))
                for n, c, s in sources
            ],
        )

    def _run_graph(
        self, ctx: RunContext, job: JobRequest, deadline: float, events: JobEvents
    ) -> dict[str, Any]:
        graph = build_graph(self.generator, deadline, self.checkpointer, events)
        config: dict[str, Any] = {
            "configurable": {"thread_id": str(ctx.job_id)},
            "recursion_limit": self.config.recursion_limit,
        }
        result: dict[str, Any] = graph.invoke(self._input(graph, config, job, ctx), config)
        return result

    def _input(
        self, graph: Any, config: dict[str, Any], job: JobRequest, ctx: RunContext
    ) -> GenerationState | None:
        if self.checkpointer is not None:
            snapshot = graph.get_state(config)
            if snapshot.next:  # прерванный запуск: продолжаем с последнего чекпоинта
                return None
        return GenerationState(
            job_id=str(ctx.job_id),
            owner_id=ctx.owner_id,
            run_id=str(ctx.run_id),
            budget_usd=str(ctx.budget_usd),
            scenario=job.scenario,
            request=job.request_text,
            presentation_id=str(job.presentation_id),
            version_id=str(job.version_id),
            documents=[d.model_dump(mode="json") for d in job.documents],
        )

    def _usage(self, ctx: RunContext) -> UsageOut | None:
        try:
            return self.services.finish(ctx)
        except Exception as error:  # учёт не должен скрывать результат задачи
            log.warning("задача %s: итог расхода недоступен (%s)", ctx.job_id, type(error).__name__)
            return None


KNOWN: tuple[tuple[type[BaseException], str], ...] = (
    (BudgetExceededError, "budget_exceeded"),
    (StructuredOutputError, "invalid_json"),
    (NoUsableDocumentsError, "no_usable_documents"),
    (GraphRecursionError, "recursion_limit"),
    (JobTimeoutError, "timeout"),
    (AgentIncompleteError, "agent_incomplete"),
    (NoSourceError, "no_source"),
)


def error_code(error: BaseException) -> str:
    """Код ошибки; ищется и в цепочке причин (клиент OpenAI оборачивает отказ бюджета)."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for kind, code in KNOWN:
            if isinstance(current, kind):
                return code
        if isinstance(current, ServiceError):
            return current.code
        current = current.__cause__ or current.__context__
    return _openai_error_code(error) or "internal_error"


def _openai_error_code(error: BaseException) -> str | None:
    """Ошибки клиента OpenAI (модель Deep Agent ходит в models /v1/chat/completions)."""
    if not type(error).__module__.startswith("openai"):
        return None
    status = getattr(error, "status_code", None)
    body = getattr(error, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    if status == 402 or code == "budget_exceeded":
        return "budget_exceeded"
    if isinstance(code, str) and code:
        return code
    return "models_unavailable"


def error_message(code: str, error: BaseException) -> str:
    if code == "internal_error":
        return ERROR_TEXT[code]
    if isinstance(error, ServiceError):
        return error.message[:500] or ERROR_TEXT.get(code, code)
    return str(error)[:500] or ERROR_TEXT.get(code, code)
