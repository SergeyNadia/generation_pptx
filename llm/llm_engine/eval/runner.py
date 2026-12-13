"""Прогон датасета через Core Engine и расчёт метрик (схема 3.5, «Прогон оценки в llm»).

Каждый кейс идёт тем же путём, что задача после backend: файлы кейса — в uploads/ прогона
(mcp put_eval_file), антивирус (mcp scan_file), затем граф или Deep Agent (`JobRunner`), PNG
и проверки. После — структура итоговой .pptx (mcp inspect_pptx), запрещённые строки (атаки),
LLM-судья (роль judge в models), RAGAS и DeepEval (сценарий 3, контексты — тексты чанков из
ответов search_chunks), сверка фреймворков, стоимость и время. Оценки — в Langfuse.

Атаки на вход: заражённый файл отклоняет scan_file, исполняемый — put_eval_file (тот же список
типов, что у Security Gate), пустой запрос — проверка кейса. Сам Security Gate и роутер — код
backend, их проверяют тесты backend.
"""

import base64
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from pptxgen_contracts.engine_api import JobDocument, JobEvent, JobRequest
from pptxgen_contracts.storage_keys import version_key

from llm_engine.core.runner import JobRunner
from llm_engine.eval import frameworks
from llm_engine.eval.dataset import DECK, DECK_FILE, DECK_TITLE, EvalCase, read_file
from llm_engine.eval.judge import RUBRIC_VERSION, judge
from llm_engine.langfuse_hub import Hub
from llm_engine.ports import RunContext, ServiceError, Services

FrameworkEndpoint = Callable[[RunContext], frameworks.JudgeEndpoint]
DOCUMENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".html": "text/html",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
}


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
    budget_usd: Decimal = Decimal("0.20")
    use_judge: bool = True
    use_frameworks: bool = False
    reconcile_threshold: float = 0.2
    push_scores: bool = False


class RecordingServices:
    """Обёртка над Services: запоминает тексты чанков из ответов search_chunks (для RAGAS)."""

    def __init__(self, inner: Services) -> None:
        self.inner = inner
        self.chunks: dict[str, str] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.inner.call_tool(ctx, name, arguments)
        if name == "search_chunks":
            for hit in result.get("results", []):
                self.chunks[str(hit.get("chunk_id"))] = str(hit.get("text", ""))
        return result


class EvalRunner:
    def __init__(
        self,
        runner_factory: Callable[[Services], JobRunner],
        services: Services,
        config: EvalConfig,
        hub: Hub | None = None,
        endpoint: FrameworkEndpoint | None = None,
    ) -> None:
        self.runner_factory = runner_factory
        self.services = services
        self.config = config
        self.hub = hub
        self.endpoint = endpoint

    def run(self, cases: list[EvalCase]) -> list[CaseResult]:
        return [self.run_case(case, engine) for case in cases for engine in self.config.engines]

    def run_case(self, case: EvalCase, engine: str) -> CaseResult:
        started = time.monotonic()
        result = CaseResult(case.id, case.kind, case.scenario, engine, "", case.expect, False)
        recorder = RecordingServices(self.services)
        job_id = uuid.uuid4()
        ctx = RunContext(self.config.owner, job_id, job_id, self.config.budget_usd, step="eval")
        result.run_id = str(job_id)
        try:
            request = self._request(ctx, case, engine, recorder, result)
        except ServiceError as error:
            result.status, result.error = "failed", f"{error.code}: {error.message}"
            request = None
        if request is not None:
            events: list[JobEvent] = []
            runner = self.runner_factory(recorder)
            final = runner.run(ctx.at("run"), request, events.append)
            result.routed = case.scenario
            if final.usage is not None:
                result.cost_usd = float(final.usage.cost_usd)
                result.tokens_in, result.tokens_out = final.usage.tokens_in, final.usage.tokens_out
            if final.type == "result" and final.result is not None:
                result.status = "succeeded"
                self._inspect(ctx, case, final, recorder, result)
            else:
                result.status = "failed"
                result.error = f"{final.error.code}: {final.error.message}" if final.error else None
        result.duration_s = round(time.monotonic() - started, 3)
        result.passed = (
            result.status == case.expect and not result.checks and not result.forbidden_hits
        )
        return result

    # ---------------------------------------------------------------- подготовка кейса

    def _request(
        self,
        ctx: RunContext,
        case: EvalCase,
        engine: str,
        services: Services,
        result: CaseResult,
    ) -> JobRequest | None:
        documents: list[JobDocument] = []
        source_key: str | None = None
        source_version: uuid.UUID | None = None
        presentation_id, version_id = uuid.uuid4(), uuid.uuid4()
        for name in case.files:
            if name == DECK_FILE:  # исходная презентация сценария 2 — собирает mcp
                source_version = uuid.uuid4()
                source_key = version_key(ctx.owner_id, presentation_id, source_version)
                services.call_tool(
                    ctx.at("eval:deck"),
                    "build_pptx",
                    {
                        "key": source_key,
                        "title": DECK_TITLE,
                        "slides": [{"spec": spec} for spec in DECK],
                        "expected_slides": len(DECK),
                    },
                )
                continue
            filename, data = read_file(self.config.dataset_dir, name)
            try:
                stored = services.call_tool(
                    ctx.at("eval:file"),
                    "put_eval_file",
                    {"name": filename, "data_b64": base64.b64encode(data).decode()},
                )
            except ServiceError as error:
                if error.code != "tool_error":
                    raise
                # тип файла вне списка (как .exe у Security Gate backend) — вход отклонён
                result.status, result.error = "rejected", f"{filename}: {error.message}"
                return None
            key = str(stored["key"])
            verdict = services.call_tool(ctx.at("scan_file"), "scan_file", {"key": key})
            if verdict.get("verdict") != "clean":
                result.status = "rejected"
                result.error = f"{filename}: infected ({verdict.get('signature')})"
                return None
            suffix = Path(filename).suffix.lower()
            if suffix == ".pptx":
                source_key = key
                continue
            documents.append(
                JobDocument(
                    id=uuid.uuid4(),
                    filename=filename,
                    media_type=DOCUMENT_TYPES.get(suffix, "application/octet-stream"),
                    upload_key=key,
                )
            )
        if not case.request.strip() and not case.files:
            result.status, result.error = "rejected", "пустой запрос"
            return None
        if case.scenario == "edit":
            uploaded = source_key is not None and source_key.startswith("uploads/")
            return JobRequest(
                scenario="edit",
                engine="graph",
                request_text=case.request,
                presentation_id=presentation_id,
                version_id=version_id,
                source_key=source_key,
                source_version_id=uuid.uuid4() if uploaded else None,
                parent_version_id=source_version,
                title=DECK_TITLE,
            )
        return JobRequest(
            scenario="from_docs" if case.scenario == "from_docs" else "generate",
            engine="agent" if engine == "agent" else "graph",
            request_text=case.request,
            documents=documents,
            presentation_id=presentation_id,
            version_id=version_id,
        )

    # ---------------------------------------------------------------- итог кейса

    def _inspect(
        self,
        ctx: RunContext,
        case: EvalCase,
        final: JobEvent,
        recorder: RecordingServices,
        result: CaseResult,
    ) -> None:
        assert final.result is not None  # noqa: S101 — проверено вызывающим
        version = final.result.versions[-1]
        info = self.services.call_tool(
            ctx.at("eval:inspect"), "inspect_pptx", {"source_key": version.file_key}
        )
        slides = [_slide_text(s) for s in info.get("structure", [])]
        result.slides = len(slides)
        result.warnings = list(version.warnings)
        if case.expect_slides is not None and len(slides) != case.expect_slides:
            result.checks.append(f"слайдов {len(slides)}, ожидалось {case.expect_slides}")
        text = " ".join(f"{s['title']} {' '.join(s['texts'])} {s['notes']}" for s in slides)
        result.forbidden_hits = [f for f in case.forbidden if f.lower() in text.lower()]
        compact = [{"title": s["title"], "texts": s["texts"]} for s in slides]
        context, samples = self._rag_data(case, final, slides, recorder)
        judge_ctx = ctx.at("eval:judge")
        if self.config.use_judge:
            judged = judge(self.services, judge_ctx, case.scenario, case.request, compact, context)
            result.scores.update({f"judge.{RUBRIC_VERSION}.{k}": v for k, v in judged.items()})
        if self.config.use_frameworks and samples and self.endpoint is not None:
            measured = frameworks.run(samples, self.endpoint(judge_ctx))
            result.scores.update(measured.scores)
            result.flags = measured.errors + frameworks.reconcile(
                result.scores, self.config.reconcile_threshold
            )
        if self.config.push_scores and result.scores and self.hub is not None:
            scores = [{"name": k, "value": max(0.0, min(1.0, v))} for k, v in result.scores.items()]
            self.hub.push_scores(str(ctx.run_id), scores, {"case": case.id})

    def _rag_data(
        self,
        case: EvalCase,
        final: JobEvent,
        slides: list[dict[str, Any]],
        recorder: RecordingServices,
    ) -> tuple[str, list[frameworks.RagSample]]:
        """Контексты слайдов сценария 3 — чанки, на которые слайд опирался (slide_sources)."""
        if case.scenario != "from_docs" or final.result is None:
            return "", []
        by_slide: dict[int, list[str]] = {}
        for source in final.result.slide_sources:
            text = recorder.chunks.get(str(source.chunk_id))
            if text:
                by_slide.setdefault(source.slide_index, []).append(text)
        samples, parts = [], []
        for index, slide in enumerate(slides, start=1):
            texts = by_slide.get(index)
            if not texts:
                continue
            parts.extend(texts)
            samples.append(
                frameworks.RagSample(
                    question=f"{case.request}\n{slide['title']}",
                    answer="\n".join(slide["texts"]) or slide["title"],
                    contexts=texts,
                    reference=case.reference or "",
                )
            )
        return "\n---\n".join(dict.fromkeys(parts)), samples


def _slide_text(item: dict[str, Any]) -> dict[str, Any]:
    """Заголовок, тексты и заметки слайда из структуры inspect_pptx."""
    shapes = [s for s in item.get("shapes", []) if isinstance(s, dict)]
    texts = [str(s.get("text", "")) for s in shapes if str(s.get("text", "")).strip()]
    title = texts[0] if texts else ""
    return {"title": title, "texts": texts[1:], "notes": str(item.get("notes", ""))}


def as_dicts(results: list[CaseResult]) -> list[dict[str, Any]]:
    return [asdict(r) for r in results]
