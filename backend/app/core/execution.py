"""Запуск задачи в llm и запись итога (уровень 2: «backend передаёт задачу в llm»).

Воркер backend (очередь Redis Streams) берёт задачу, собирает JobRequest из базы app и вызывает
llm POST /v1/jobs с JWT (owner_id, run_id, job_id, бюджет). По событиям ответа:
- document — статус документа после Quality Gate (indexed, rejected с причиной);
- result — презентация, версии (ключи файлов сверяются: свой владелец, своя презентация,
  своя версия), число PNG, замечания проверок, slide_sources, итог расхода; задача succeeded;
- error — задача failed с кодом и причиной.
id презентации и версий выдаёт backend заранее и детерминированно от id задачи: повторная
доставка той же задачи (воркер упал) даёт те же ключи, а граф в llm продолжает с чекпоинта.
llm недоступен или занят — исключение: сообщение очереди без ACK, задачу возьмёт другой воркер.
"""

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

from pptxgen_contracts.engine_api import JobDocument, JobEvent, JobRequest, JobResult
from pptxgen_contracts.storage_keys import version_key

from app.core.ports import (
    JobRecord,
    LlmClient,
    LlmServiceError,
    NewVersion,
    Repository,
    RunContext,
    SlideSourceRecord,
)

log = logging.getLogger("pptxgen.execution")
RUNNABLE_SCENARIOS = frozenset({"generate", "from_docs", "edit"})
DONE = frozenset({"succeeded", "failed", "cancelled", "needs_input"})
TRANSIENT = frozenset({"busy", "llm_unavailable"})
SOURCE_STATUSES = frozenset({"clean", "parsed", "indexed"})


class JobExecutor:
    def __init__(
        self,
        repo: Repository,
        llm: LlmClient,
        budget_usd: Decimal,
        engine: str = "graph",
        retry_transient: bool = False,
    ) -> None:
        self.repo = repo
        self.llm = llm
        self.budget_usd = budget_usd
        self.engine = engine
        self.retry_transient = retry_transient  # в воркере очереди: повтор вместо failed

    def run(self, owner_id: str, job_id: uuid.UUID) -> JobRecord:
        job = self.repo.get_job(owner_id, job_id)
        if job is None:
            raise LookupError(job_id)
        if job.status in DONE:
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
        ctx = RunContext(owner_id, run_id, job_id, self.budget_usd, step="run")
        try:
            request = self.request(job)
        except ValueError as error:
            return self._fail(job, f"no_source: {error}")
        final: JobEvent | None = None
        try:
            for event in self.llm.run_job(ctx, request):
                if event.type == "document" and event.document is not None:
                    self._document(owner_id, event)
                elif event.type in ("result", "error"):
                    final = event
        except LlmServiceError as error:
            if self.retry_transient and error.code in TRANSIENT:
                raise  # без ACK: задачу возьмёт другой воркер, граф продолжит с чекпоинта
            return self._fail(job, f"{error.code}: {error.message}"[:1000])
        if final is None:
            if self.retry_transient:
                raise LlmServiceError("llm_unavailable", "поток задачи оборвался без итога")
            return self._fail(job, "llm_unavailable: поток задачи оборвался без итога")
        usage = _usage(final)
        if final.type == "error" or final.result is None:
            code = final.error.code if final.error else "internal_error"
            message = final.error.message if final.error else "нет итога"
            return self._fail(job, f"{code}: {message}"[:1000], **usage)
        try:
            presentation_id = self._save(job, request, final.result)
        except ValueError as error:
            log.error("задача %s: итог llm отклонён: %s", job_id, error)
            return self._fail(job, f"invalid_result: {error}", **usage)
        return self.repo.update_job(
            owner_id,
            job_id,
            status="succeeded",
            presentation_id=presentation_id,
            finished_at=datetime.now(UTC),
            **usage,
        )

    # ---------------------------------------------------------------- запрос в llm

    def request(self, job: JobRecord) -> JobRequest:
        owner = job.owner_id
        presentation_id = uuid.uuid5(job.id, "presentation")
        version_id = uuid.uuid5(job.id, "version")
        documents = [
            d for d in self.repo.list_documents(owner, job.id) if d.status in SOURCE_STATUSES
        ]
        base: dict[str, Any] = {
            "scenario": job.scenario,
            "engine": job.engine or self.engine,
            "request_text": job.request_text,
            "presentation_id": presentation_id,
            "version_id": version_id,
        }
        if job.scenario != "edit":
            base["documents"] = [
                JobDocument(
                    id=d.id, filename=d.filename, media_type=d.media_type, upload_key=d.upload_key
                )
                for d in documents
                if not d.filename.lower().endswith(".pptx")
            ]
            return JobRequest(**base)
        if job.presentation_id is not None:  # правка сохранённой презентации
            presentation = self.repo.get_presentation(owner, job.presentation_id)
            if presentation is None or presentation.current_version_id is None:
                raise ValueError("презентация не найдена")
            current = self.repo.get_version(owner, presentation.current_version_id)
            if current is None:
                raise ValueError("версия презентации не найдена")
            return JobRequest(
                **{**base, "presentation_id": presentation.id},
                source_key=current.file_key,
                parent_version_id=current.id,
                title=presentation.title,
            )
        decks = [d for d in documents if d.filename.lower().endswith(".pptx")]
        if len(decks) != 1:
            raise ValueError(f"нужен ровно один .pptx, а получено {len(decks)}")
        return JobRequest(
            **base,
            source_key=decks[0].upload_key,
            source_version_id=uuid.uuid5(job.id, "source"),
            title=PurePosixPath(decks[0].filename).stem[:120] or "Презентация",
        )

    # ---------------------------------------------------------------- итог

    def _document(self, owner_id: str, event: JobEvent) -> None:
        update = event.document
        assert update is not None  # noqa: S101 — проверено вызывающим
        changes: dict[str, Any] = {"status": update.status, "reject_reason": update.reject_reason}
        if update.language:
            changes["language"] = update.language
        if update.parsed_key:
            changes["parsed_key"] = update.parsed_key
        try:
            self.repo.update_document(owner_id, update.id, **changes)
        except LookupError:
            log.warning("документ %s из события llm не найден у владельца", update.id)

    def _save(self, job: JobRecord, request: JobRequest, result: JobResult) -> uuid.UUID:
        owner = job.owner_id
        if result.presentation_id != request.presentation_id:
            raise ValueError("чужая презентация в итоге")
        allowed = {request.version_id, request.source_version_id} - {None}
        for version in result.versions:
            if version.id not in allowed:
                raise ValueError(f"неожиданная версия {version.id}")
            if version.file_key != version_key(owner, result.presentation_id, version.id):
                raise ValueError("ключ файла версии не совпадает с владельцем и версией")
        presentation = self.repo.get_presentation(owner, result.presentation_id)
        if presentation is None:
            presentation = self.repo.create_presentation(
                owner, result.title or "Презентация", result.presentation_id
            )
        known = {v.id for v in self.repo.list_versions(owner, presentation.id)}
        last = None
        for version in result.versions:
            if version.id not in known:  # повторная доставка: версия уже записана
                self.repo.add_version(
                    owner,
                    presentation.id,
                    NewVersion(
                        file_key=version.file_key,
                        id=version.id,
                        parent_version_id=version.parent_version_id,
                        job_id=job.id,
                        operations=tuple(version.operations),
                        slide_count=version.slide_count,
                        slide_hashes=tuple(version.slide_hashes),
                    ),
                )
            self.repo.set_version_report(
                owner, version.id, version.preview_count, list(version.warnings)
            )
            last = version.id
        if last is not None:
            self.repo.set_current_version(owner, presentation.id, last)
            if result.slide_sources:
                self.repo.add_slide_sources(
                    owner,
                    last,
                    [
                        SlideSourceRecord(s.slide_index, s.chunk_id, s.score)
                        for s in result.slide_sources
                    ],
                )
        return presentation.id

    def _fail(self, job: JobRecord, error: str, **changes: Any) -> JobRecord:
        log.warning("задача %s: failed — %s", job.id, error[:300])
        return self.repo.update_job(
            job.owner_id,
            job.id,
            status="failed",
            error=error,
            finished_at=datetime.now(UTC),
            **changes,
        )


def _usage(event: JobEvent) -> dict[str, Any]:
    if event.usage is None:
        return {}
    return {
        "cost_usd": event.usage.cost_usd,
        "tokens_in": event.usage.tokens_in,
        "tokens_out": event.usage.tokens_out,
    }
