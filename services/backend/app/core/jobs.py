"""Жизненный цикл задачи (разделы 4.1, 5.1): Gate → карантин в S3 → антивирус → job → роутер.

Порядок как в 4.1: сначала проверки и антивирус, и только потом запись задачи в базу.
Заражённый или отклонённый файл в хранилище не остаётся.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from app.core.keys import upload_key
from app.core.ports import (
    DocumentRecord,
    FileStore,
    JobRecord,
    ModelClient,
    NewDocument,
    NotFoundError,
    Repository,
    RunContext,
)
from app.core.router import QUESTIONS, Choice, Outcome, RouteDecision, route
from app.security.gate import (
    MEDIA_TYPES,
    CheckedFile,
    FileKind,
    GateError,
    GateLimits,
    IncomingFile,
    Rejection,
    check_files,
)

MAX_TEXT_LENGTH = 4000
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
KIND_BY_MEDIA_TYPE = {media: kind for kind, media in MEDIA_TYPES.items()}


class EmptyRequestError(Exception):
    """Ни текста, ни файлов: «Вы ничего не отправили»."""


class TextTooLongError(ValueError):
    pass


class ConflictError(Exception):
    """Действие недопустимо в текущем статусе задачи."""


@dataclass(frozen=True)
class SubmitResult:
    job: JobRecord
    decision: RouteDecision
    documents: list[DocumentRecord]


def question_for(job: JobRecord) -> str | None:
    if job.status != "needs_input" or job.router_outcome is None:
        return None
    return QUESTIONS.get(Outcome(job.router_outcome))


class JobService:
    def __init__(
        self,
        repo: Repository,
        files: FileStore,
        models: ModelClient,
        limits: GateLimits,
        budget_usd: Decimal,
    ) -> None:
        self.repo = repo
        self.files = files
        self.models = models
        self.limits = limits
        self.budget_usd = budget_usd

    def submit(self, owner_id: str, text: str, incoming: list[IncomingFile]) -> SubmitResult:
        text = text.strip()
        if len(text) > MAX_TEXT_LENGTH:
            raise TextTooLongError(f"текст длиннее {MAX_TEXT_LENGTH} символов")
        checked = _unique(check_files(incoming, self.limits))  # шаги 1–5
        preview = route(text, [f.kind for f in checked])
        if preview.outcome is Outcome.EMPTY:
            raise EmptyRequestError(QUESTIONS[Outcome.EMPTY])

        job_id = uuid.uuid4()
        ctx = RunContext(owner_id, uuid.uuid4(), job_id, self.budget_usd, step="security_gate")
        stored = self._quarantine_and_scan(ctx, checked)  # шаги 6–7

        try:
            self.repo.create_job(owner_id, text, job_id=job_id)
            documents = [
                self.repo.add_document(
                    owner_id,
                    job_id,
                    NewDocument(f.filename, f.media_type, f.size, f.sha256, key, status="clean"),
                )
                for f, key in stored
            ]
            job = self._apply_route(owner_id, job_id, preview, run_id=ctx.run_id)
        except Exception:
            for _, key in stored:
                self.files.delete(key)
            raise
        return SubmitResult(job, preview, documents)

    def reply(
        self, owner_id: str, job_id: uuid.UUID, text: str, choice: Choice | None = None
    ) -> SubmitResult:
        job = self.repo.get_job(owner_id, job_id)
        if job is None:
            raise NotFoundError(job_id)
        if job.status != "needs_input":
            raise ConflictError("ответ принимается только у задачи, которая ждёт уточнения")
        combined = f"{job.request_text}\n{text.strip()}".strip()
        if len(combined) > MAX_TEXT_LENGTH:
            raise TextTooLongError(f"текст длиннее {MAX_TEXT_LENGTH} символов")
        documents = self.repo.list_documents(owner_id, job_id)
        kinds = [KIND_BY_MEDIA_TYPE[d.media_type] for d in documents]
        decision = route(combined, kinds, choice=choice)
        self.repo.update_job(owner_id, job_id, request_text=combined)
        updated = self._apply_route(owner_id, job_id, decision)
        return SubmitResult(updated, decision, documents)

    def _apply_route(
        self,
        owner_id: str,
        job_id: uuid.UUID,
        decision: RouteDecision,
        run_id: uuid.UUID | None = None,
    ) -> JobRecord:
        changes: dict[str, object] = {
            "router_outcome": decision.outcome.value,
            "scenario": decision.scenario,
            "status": "needs_input" if decision.outcome.asks_user else "queued",
        }
        if run_id is not None:
            changes["run_id"] = run_id
        return self.repo.update_job(owner_id, job_id, **changes)

    def _quarantine_and_scan(
        self, ctx: RunContext, checked: list[CheckedFile]
    ) -> list[tuple[CheckedFile, str]]:
        stored: list[tuple[CheckedFile, str]] = []
        try:
            for item in checked:
                key = upload_key(ctx.owner_id, ctx.job_id, item.extension)
                self.files.put(key, item.data, item.media_type)
                stored.append((item, key))
            infected = []
            for item, key in stored:
                verdict = self.models.call_tool(ctx.at("scan_file"), "scan_file", {"key": key})
                if verdict.get("verdict") != "clean":
                    infected.append(item.filename)
        except Exception:
            for _, key in stored:
                self.files.delete(key)
            raise
        if infected:
            for _, key in stored:
                self.files.delete(key)
            raise GateError(
                [
                    Rejection(name, "infected", "Файл не прошёл антивирусную проверку")
                    for name in infected
                ]
            )
        return stored


def _unique(files: list[CheckedFile]) -> list[CheckedFile]:
    """Один и тот же файл дважды в запросе сохраняется один раз."""
    seen: set[str] = set()
    result = []
    for item in files:
        if item.sha256 not in seen:
            seen.add(item.sha256)
            result.append(item)
    return result


def kind_of(document: DocumentRecord) -> FileKind:
    return KIND_BY_MEDIA_TYPE[document.media_type]
