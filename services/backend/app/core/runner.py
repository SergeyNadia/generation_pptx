"""Выполнение задачи генерации: статусы, лимиты, чекпоинты, итог расхода (разделы 4.4, 4.7).

queued → running → succeeded | failed. Ошибка превращается в код и понятную причину:
budget_exceeded, invalid_json, no_usable_documents, recursion_limit, timeout, коды llm
(llm_unavailable, role_not_configured …) и internal_error. Повторный запуск той же задачи
продолжает граф с последнего чекпоинта (thread_id = id задачи).
"""

import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from langgraph.errors import GraphRecursionError

from app.core.agent import AgentEngine, AgentIncompleteError
from app.core.checks import DeckCheckError
from app.core.edit_service import EditService, NoSourceError
from app.core.editing import EditError, VerificationError
from app.core.finish import Finisher
from app.core.generation import Generator, NoUsableDocumentsError
from app.core.graph import GenerationState, JobTimeoutError, build_graph
from app.core.ports import (
    BudgetExceededError,
    JobRecord,
    ModelClient,
    ModelServiceError,
    Repository,
    RunContext,
)
from app.core.structured import StructuredOutputError

log = logging.getLogger("pptxgen.runner")
GENERATION_SCENARIOS = frozenset({"generate", "from_docs"})
RUNNABLE_SCENARIOS = GENERATION_SCENARIOS | {"edit"}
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
    job_timeout_s: float = 600.0
    budget_usd: Decimal = Decimal("0.20")


class JobRunner:
    def __init__(
        self,
        repo: Repository,
        models: ModelClient,
        generator: Generator,
        config: RunnerConfig,
        checkpointer: Any = None,
        agent: AgentEngine | None = None,
        editor: EditService | None = None,
        finisher: Finisher | None = None,
    ) -> None:
        self.repo = repo
        self.models = models
        self.generator = generator
        self.config = config
        self.checkpointer = checkpointer
        self.agent = agent
        self.editor = editor
        self.finisher = finisher

    def run(self, owner_id: str, job_id: uuid.UUID) -> JobRecord:
        job = self.repo.get_job(owner_id, job_id)
        if job is None:
            raise LookupError(job_id)
        if job.status in ("succeeded", "failed", "cancelled", "needs_input"):
            return job
        if job.scenario not in RUNNABLE_SCENARIOS:
            raise ValueError(f"сценарий {job.scenario!r} не выполняется")
        run_id = job.run_id or uuid.uuid4()
        job = self.repo.update_job(
            owner_id,
            job_id,
            status="running",
            run_id=run_id,
            started_at=job.started_at or datetime.now(UTC),
            error=None,
        )
        ctx = RunContext(owner_id, run_id, job_id, self.config.budget_usd, step="run")
        deadline = time.monotonic() + self.config.job_timeout_s
        try:
            if job.scenario == "edit":
                if self.editor is None:
                    raise NoSourceError("сценарий изменения не настроен")
                presentation_id = self.editor.run(ctx, job, deadline)
            elif job.engine == "agent":
                presentation_id = self._run_agent(ctx, job, deadline)
            else:
                presentation_id = self._run_graph(ctx, job, deadline)
        except Exception as error:  # всё превращается в понятную причину в задаче
            code = error_code(error)
            if code == "internal_error":
                log.exception("задача %s: внутренняя ошибка", job_id)
            return self._finish(ctx, status="failed", error=f"{code}: {error_message(code, error)}")
        if self.finisher is not None:
            try:  # превью и замечания: сбой здесь не отменяет готовую версию
                self.finisher.finish(ctx, presentation_id, str(job.scenario))
            except Exception:
                log.exception("задача %s: завершение (превью) не удалось", job_id)
        return self._finish(ctx, status="succeeded", presentation_id=presentation_id)

    def _run_graph(self, ctx: RunContext, job: JobRecord, deadline: float) -> uuid.UUID:
        graph = build_graph(self.generator, deadline, self.checkpointer)
        config: dict[str, Any] = {
            "configurable": {"thread_id": str(job.id)},
            "recursion_limit": self.config.recursion_limit,
        }
        result = graph.invoke(self._input(graph, config, job, ctx), config)
        return uuid.UUID(result["presentation_id"])

    def _run_agent(self, ctx: RunContext, job: JobRecord, deadline: float) -> uuid.UUID:
        if self.agent is None:
            raise AgentIncompleteError("режим Deep Agent не настроен")
        version, _ = self.agent.run(ctx, job.request_text, str(job.scenario), deadline)
        return version.presentation_id

    def _input(
        self, graph: Any, config: dict[str, Any], job: JobRecord, ctx: RunContext
    ) -> GenerationState | None:
        if self.checkpointer is not None:
            snapshot = graph.get_state(config)
            if snapshot.next:  # прерванный запуск: продолжаем с последнего чекпоинта
                return None
        return GenerationState(
            job_id=str(job.id),
            owner_id=job.owner_id,
            run_id=str(ctx.run_id),
            budget_usd=str(ctx.budget_usd),
            scenario=str(job.scenario),
            request=job.request_text,
        )

    def _finish(self, ctx: RunContext, **changes: Any) -> JobRecord:
        try:
            usage = self.models.finish_run(ctx)
            changes.update(
                cost_usd=usage.cost_usd, tokens_in=usage.tokens_in, tokens_out=usage.tokens_out
            )
        except Exception as error:  # учёт не должен скрывать результат задачи
            log.warning("задача %s: итог расхода недоступен (%s)", ctx.job_id, type(error).__name__)
        return self.repo.update_job(
            ctx.owner_id, ctx.job_id, finished_at=datetime.now(UTC), **changes
        )


def error_code(error: Exception) -> str:
    if isinstance(error, BudgetExceededError):
        return "budget_exceeded"
    if isinstance(error, StructuredOutputError):
        return "invalid_json"
    if isinstance(error, NoUsableDocumentsError):
        return "no_usable_documents"
    if isinstance(error, GraphRecursionError):
        return "recursion_limit"
    if isinstance(error, JobTimeoutError):
        return "timeout"
    if isinstance(error, DeckCheckError):
        return "checks_failed"
    if isinstance(error, AgentIncompleteError):
        return "agent_incomplete"
    if isinstance(error, VerificationError):
        return "verification_failed"
    if isinstance(error, NoSourceError):
        return "no_source"
    if isinstance(error, EditError):
        return "edit_failed"
    if isinstance(error, ModelServiceError):
        return error.code
    return _openai_error_code(error) or "internal_error"


def _openai_error_code(error: Exception) -> str | None:
    """Ошибки клиента OpenAI (модель Deep Agent ходит в llm через /v1/chat/completions)."""
    module = type(error).__module__
    if not module.startswith("openai"):
        return None
    status = getattr(error, "status_code", None)
    body = getattr(error, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    if status == 402 or code == "budget_exceeded":
        return "budget_exceeded"
    if isinstance(code, str) and code:
        return code
    return "llm_unavailable"


def error_message(code: str, error: Exception) -> str:
    if code == "internal_error":
        return ERROR_TEXT[code]
    return str(error)[:500] or ERROR_TEXT.get(code, code)


class JobExecutor:
    """Запуск задач в фоне внутри процесса backend. [Допущение] Очереди нет: после
    перезапуска незавершённые задачи продолжаются с чекпоинта (resume_pending)."""

    def __init__(self, runner_factory: Callable[[], JobRunner], workers: int = 2) -> None:
        self.runner_factory = runner_factory
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")

    def submit(self, owner_id: str, job_id: uuid.UUID) -> Future[JobRecord]:
        return self.pool.submit(self.runner_factory().run, owner_id, job_id)

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


class InlineExecutor:
    """Синхронный запуск — для тестов и режима без фоновых потоков."""

    def __init__(self, runner_factory: Callable[[], JobRunner]) -> None:
        self.runner_factory = runner_factory
        self.results: list[JobRecord] = []

    def submit(self, owner_id: str, job_id: uuid.UUID) -> JobRecord:
        result = self.runner_factory().run(owner_id, job_id)
        self.results.append(result)
        return result

    def shutdown(self) -> None:
        return None
