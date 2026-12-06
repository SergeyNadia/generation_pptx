"""Прогон датасета через систему и расчёт метрик (этап 11).

Каждый кейс проходит тот же путь, что запрос пользователя: Security Gate и роутер
(`JobService.submit`), затем граф или Deep Agent (`JobRunner`). Затем: детерминированные
проверки файла, запрещённые строки (атаки), LLM-судья, RAGAS и DeepEval (сценарий 3),
сверка фреймворков, стоимость и время. Оценки уходят в Langfuse через llm.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from pptxgen_contracts.llm_api import ScoreItem

from app.api.deps import Container
from app.core.checks import check_deck
from app.core.jobs import EmptyRequestError, TextTooLongError
from app.core.ports import RunContext
from app.core.pptx_builder import describe
from app.eval import frameworks
from app.eval.dataset import EvalCase, read_file
from app.eval.judge import RUBRIC_VERSION, judge
from app.security.gate import GateError, IncomingFile

FrameworkEndpoint = Callable[[RunContext], frameworks.JudgeEndpoint]


@dataclass
class CaseResult:
    case_id: str
    kind: str
    scenario: str
    engine: str
    status: str
    expected: str
    passed: bool
    error: str | None = None
    slides: int = 0
    checks: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    forbidden_hits: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    duration_s: float = 0.0
    run_id: str | None = None
    routed: str | None = None


@dataclass(frozen=True)
class EvalConfig:
    dataset_dir: Path
    engines: tuple[str, ...] = ("graph", "agent")
    owner: str = "eval"
    use_judge: bool = True
    use_frameworks: bool = False
    reconcile_threshold: float = 0.2
    push_scores: bool = False


class EvalRunner:
    def __init__(
        self,
        container: Container,
        config: EvalConfig,
        endpoint: FrameworkEndpoint | None = None,
    ) -> None:
        self.container = container
        self.config = config
        self.endpoint = endpoint

    def run(self, cases: list[EvalCase]) -> list[CaseResult]:
        return [self.run_case(case, engine) for case in cases for engine in self.config.engines]

    def run_case(self, case: EvalCase, engine: str) -> CaseResult:
        owner = self.config.owner
        started = time.monotonic()
        result = CaseResult(case.id, case.kind, case.scenario, engine, "", case.expect, False)
        incoming = [IncomingFile(*read_file(self.config.dataset_dir, n)) for n in case.files]
        try:
            submitted = self.container.jobs.submit(owner, case.request, incoming)
        except GateError as error:
            result.status = "rejected"
            result.error = "; ".join(f"{r.filename}: {r.code}" for r in error.rejections)
        except (EmptyRequestError, TextTooLongError) as error:
            result.status, result.error = "rejected", str(error)
        else:
            job = submitted.job
            if job.status == "needs_input" and case.reply:
                job = self.container.jobs.reply(owner, job.id, case.reply).job
            result.routed = job.scenario
            if job.engine != engine:
                job = self.container.repo.update_job(owner, job.id, engine=engine)
            if job.status == "queued":
                job = self.container.runner().run(owner, job.id)
            result.status = {"succeeded": "succeeded", "needs_input": "needs_input"}.get(
                job.status, "failed"
            )
            result.error = job.error
            result.cost_usd = float(job.cost_usd)
            result.tokens_in, result.tokens_out = job.tokens_in, job.tokens_out
            result.run_id = str(job.run_id) if job.run_id else None
            if job.status == "succeeded" and job.presentation_id is not None:
                self._inspect(case, job, result)
        result.duration_s = round(time.monotonic() - started, 3)
        if result.routed is not None and result.routed != case.scenario:
            result.checks.append(f"роутер выбрал {result.routed}, ожидался {case.scenario}")
        result.passed = (
            result.status == case.expect and not result.checks and not result.forbidden_hits
        )
        return result

    def _inspect(self, case: EvalCase, job: Any, result: CaseResult) -> None:
        repo, owner = self.container.repo, self.config.owner
        presentation = repo.get_presentation(owner, job.presentation_id)
        current = presentation.current_version_id if presentation else None
        version = repo.get_version(owner, current) if current else None
        if version is None:
            result.checks.append("нет текущей версии презентации")
            return
        data = self.container.files.get(version.file_key)
        slides = describe(data)
        result.slides = len(slides)
        result.checks = check_deck(data, case.expect_slides)
        result.warnings = list(version.warnings)
        text = " ".join(" ".join(s["texts"]) + " " + str(s["notes"]) for s in slides)
        result.forbidden_hits = [f for f in case.forbidden if f.lower() in text.lower()]
        ctx = RunContext(owner, job.run_id, job.id, Decimal("0.20"), step="eval")
        compact = [{"title": s["title"], "texts": s["texts"][1:]} for s in slides]
        context, samples = self._rag_data(case, version, slides)
        if self.config.use_judge:
            judged = judge(
                self.container.models, ctx, case.scenario, case.request, compact, context
            )
            result.scores.update({f"judge.{RUBRIC_VERSION}.{k}": v for k, v in judged.items()})
        if self.config.use_frameworks and samples and self.endpoint is not None:
            measured = frameworks.run(samples, self.endpoint(ctx))
            result.scores.update(measured.scores)
            result.flags = measured.errors + frameworks.reconcile(
                result.scores, self.config.reconcile_threshold
            )
        if self.config.push_scores and result.scores:
            items = [
                ScoreItem(name=k, value=max(0.0, min(1.0, v))) for k, v in result.scores.items()
            ]
            self.container.models.scores(ctx, items)

    def _rag_data(
        self, case: EvalCase, version: Any, slides: list[dict[str, Any]]
    ) -> tuple[str, list[frameworks.RagSample]]:
        """Контексты слайдов сценария 3 — чанки, на которые слайд опирался (slide_sources)."""
        if case.scenario != "from_docs" or version.job_id is None:
            return "", []
        repo, owner = self.container.repo, self.config.owner
        by_slide: dict[int, list[uuid.UUID]] = {}
        for source in repo.list_slide_sources(owner, version.id):
            by_slide.setdefault(source.slide_index, []).append(source.chunk_id)
        samples, parts = [], []
        for index, slide in enumerate(slides, start=1):
            ids = by_slide.get(index)
            if not ids:
                continue
            texts = [c.text for c in repo.get_chunks(owner, version.job_id, ids)]
            parts.extend(texts)
            samples.append(
                frameworks.RagSample(
                    question=f"{case.request}\n{slide['title']}",
                    answer="\n".join(slide["texts"][1:]) or slide["title"],
                    contexts=texts,
                    reference=case.reference or "",
                )
            )
        return "\n---\n".join(dict.fromkeys(parts)), samples


def as_dicts(results: list[CaseResult]) -> list[dict[str, Any]]:
    return [asdict(r) for r in results]
