"""Фейки портов: MemoryRepository, MemoryFileStore, FakeLlmClient.

Нужны для юнит-тестов, разработки frontend на моках и режима внедрения C. Поведение
совпадает с настоящими реализациями — это проверяют контрактные тесты.
"""

import base64
import io
import re
import threading
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

from pptxgen_contracts.engine_api import (
    DocumentUpdate,
    JobError,
    JobEvent,
    JobRequest,
    JobResult,
    ScanResult,
    SlideSourceOut,
    UsageOut,
    VersionOut,
)
from pptxgen_contracts.storage_keys import preview_key, version_key

from app.adapters.s3_filestore import ObjectNotFoundError
from app.core.keys import validate_key
from app.core.ports import (
    DOCUMENT_UPDATABLE,
    JOB_UPDATABLE,
    AlreadyExistsError,
    DocumentRecord,
    JobRecord,
    NewDocument,
    NewVersion,
    NotFoundError,
    PresentationRecord,
    RunContext,
    SlideSourceRecord,
    UserRecord,
    VersionRecord,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _check_changes(changes: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = set(changes) - allowed
    if unknown:
        raise ValueError(f"нельзя менять поля: {sorted(unknown)}")


class MemoryRepository:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.users: dict[uuid.UUID, UserRecord] = {}
        self.jobs: dict[uuid.UUID, JobRecord] = {}
        self.documents: dict[uuid.UUID, DocumentRecord] = {}
        self.slide_sources: dict[uuid.UUID, list[SlideSourceRecord]] = {}
        self.presentations: dict[uuid.UUID, PresentationRecord] = {}
        self.versions: dict[uuid.UUID, VersionRecord] = {}

    # ── пользователи
    def create_user(self, login: str, password_hash: str, owner_id: str) -> UserRecord:
        with self._lock:
            if any(u.login == login or u.owner_id == owner_id for u in self.users.values()):
                raise AlreadyExistsError("логин занят")
            user = UserRecord(uuid.uuid4(), owner_id, login, password_hash, True, _now())
            self.users[user.id] = user
            return user

    def get_user_by_login(self, login: str) -> UserRecord | None:
        return next((u for u in self.users.values() if u.login == login), None)

    def get_user_by_owner(self, owner_id: str) -> UserRecord | None:
        return next((u for u in self.users.values() if u.owner_id == owner_id), None)

    # ── задачи
    def create_job(
        self, owner_id: str, request_text: str, job_id: uuid.UUID | None = None
    ) -> JobRecord:
        with self._lock:
            now = _now()
            job = JobRecord(
                id=job_id or uuid.uuid4(),
                owner_id=owner_id,
                status="queued",
                scenario=None,
                router_outcome=None,
                request_text=request_text,
                error=None,
                run_id=None,
                presentation_id=None,
                cost_usd=Decimal(0),
                tokens_in=0,
                tokens_out=0,
                created_at=now,
                updated_at=now,
                started_at=None,
                finished_at=None,
            )
            if job.id in self.jobs:
                raise AlreadyExistsError("задача уже существует")
            self.jobs[job.id] = job
            return job

    def get_job(self, owner_id: str, job_id: uuid.UUID) -> JobRecord | None:
        job = self.jobs.get(job_id)
        return job if job is not None and job.owner_id == owner_id else None

    def list_jobs(self, owner_id: str, limit: int = 50) -> list[JobRecord]:
        own = [j for j in self.jobs.values() if j.owner_id == owner_id]
        own.reverse()  # равный created_at (часы Windows ~15 мс): позже созданный — первым
        return sorted(own, key=lambda j: j.created_at, reverse=True)[:limit]

    def update_job(self, owner_id: str, job_id: uuid.UUID, /, **changes: Any) -> JobRecord:
        _check_changes(changes, JOB_UPDATABLE)
        with self._lock:
            job = self.get_job(owner_id, job_id)
            if job is None:
                raise NotFoundError(job_id)
            updated = replace(job, **changes, updated_at=_now())
            self.jobs[job_id] = updated
            return updated

    # ── документы
    def add_document(self, owner_id: str, job_id: uuid.UUID, doc: NewDocument) -> DocumentRecord:
        with self._lock:
            if self.get_job(owner_id, job_id) is None:
                raise NotFoundError(job_id)
            if any(
                d.owner_id == owner_id and d.job_id == job_id and d.sha256 == doc.sha256
                for d in self.documents.values()
            ):
                raise AlreadyExistsError("такой файл уже загружен в эту задачу")
            record = DocumentRecord(
                id=uuid.uuid4(),
                owner_id=owner_id,
                job_id=job_id,
                filename=doc.filename,
                media_type=doc.media_type,
                size_bytes=doc.size_bytes,
                sha256=doc.sha256,
                upload_key=doc.upload_key,
                parsed_key=None,
                status=doc.status,
                reject_reason=None,
                language=None,
                created_at=_now(),
            )
            self.documents[record.id] = record
            return record

    def list_documents(self, owner_id: str, job_id: uuid.UUID) -> list[DocumentRecord]:
        own = [d for d in self.documents.values() if d.owner_id == owner_id and d.job_id == job_id]
        return sorted(own, key=lambda d: d.created_at)

    def update_document(
        self, owner_id: str, document_id: uuid.UUID, /, **changes: Any
    ) -> DocumentRecord:
        _check_changes(changes, DOCUMENT_UPDATABLE)
        with self._lock:
            doc = self.documents.get(document_id)
            if doc is None or doc.owner_id != owner_id:
                raise NotFoundError(document_id)
            updated = replace(doc, **changes)
            self.documents[document_id] = updated
            return updated

    # ── связь «слайд → чанки»
    def add_slide_sources(
        self, owner_id: str, version_id: uuid.UUID, sources: list[SlideSourceRecord]
    ) -> None:
        with self._lock:
            if self.get_version(owner_id, version_id) is None:
                raise NotFoundError(version_id)
            unique = {(s.slide_index, s.chunk_id): s for s in sources}
            self.slide_sources[version_id] = sorted(
                unique.values(), key=lambda s: (s.slide_index, str(s.chunk_id))
            )

    def list_slide_sources(self, owner_id: str, version_id: uuid.UUID) -> list[SlideSourceRecord]:
        if self.get_version(owner_id, version_id) is None:
            return []
        return list(self.slide_sources.get(version_id, []))

    # ── чанки

    # ── презентации и версии
    def create_presentation(
        self, owner_id: str, title: str, presentation_id: uuid.UUID | None = None
    ) -> PresentationRecord:
        now = _now()
        record = PresentationRecord(
            presentation_id or uuid.uuid4(), owner_id, title, None, now, now
        )
        if record.id in self.presentations:
            raise AlreadyExistsError(f"презентация {record.id} уже есть")
        self.presentations[record.id] = record
        return record

    def get_presentation(
        self, owner_id: str, presentation_id: uuid.UUID
    ) -> PresentationRecord | None:
        record = self.presentations.get(presentation_id)
        return record if record is not None and record.owner_id == owner_id else None

    def list_presentations(self, owner_id: str, limit: int = 50) -> list[PresentationRecord]:
        own = [p for p in self.presentations.values() if p.owner_id == owner_id]
        own.reverse()  # равный created_at (часы Windows ~15 мс): позже созданный — первым
        return sorted(own, key=lambda p: p.created_at, reverse=True)[:limit]

    def add_version(
        self, owner_id: str, presentation_id: uuid.UUID, version: NewVersion
    ) -> VersionRecord:
        with self._lock:
            presentation = self.get_presentation(owner_id, presentation_id)
            if presentation is None:
                raise NotFoundError(presentation_id)
            if version.parent_version_id is not None:
                parent = self.get_version(owner_id, version.parent_version_id)
                if parent is None or parent.presentation_id != presentation_id:
                    raise NotFoundError(version.parent_version_id)
            number = 1 + max(
                (
                    v.version_no
                    for v in self.versions.values()
                    if v.presentation_id == presentation_id
                ),
                default=0,
            )
            if version.id is not None and version.id in self.versions:
                raise AlreadyExistsError(f"версия {version.id} уже есть")
            record = VersionRecord(
                id=version.id or uuid.uuid4(),
                owner_id=owner_id,
                presentation_id=presentation_id,
                version_no=number,
                parent_version_id=version.parent_version_id,
                job_id=version.job_id,
                file_key=version.file_key,
                operations=list(version.operations),
                slide_count=version.slide_count,
                slide_hashes=list(version.slide_hashes),
                created_at=_now(),
            )
            self.versions[record.id] = record
            self.presentations[presentation_id] = replace(
                presentation, current_version_id=record.id, updated_at=_now()
            )
            return record

    def get_version(self, owner_id: str, version_id: uuid.UUID) -> VersionRecord | None:
        record = self.versions.get(version_id)
        return record if record is not None and record.owner_id == owner_id else None

    def set_version_report(
        self, owner_id: str, version_id: uuid.UUID, preview_count: int, warnings: list[str]
    ) -> VersionRecord:
        with self._lock:
            version = self.get_version(owner_id, version_id)
            if version is None:
                raise NotFoundError(version_id)
            updated = replace(version, preview_count=preview_count, warnings=list(warnings))
            self.versions[version_id] = updated
            return updated

    def list_versions(self, owner_id: str, presentation_id: uuid.UUID) -> list[VersionRecord]:
        own = [
            v
            for v in self.versions.values()
            if v.owner_id == owner_id and v.presentation_id == presentation_id
        ]
        return sorted(own, key=lambda v: v.version_no)

    def set_current_version(
        self, owner_id: str, presentation_id: uuid.UUID, version_id: uuid.UUID
    ) -> PresentationRecord:
        with self._lock:
            presentation = self.get_presentation(owner_id, presentation_id)
            version = self.get_version(owner_id, version_id)
            if (
                presentation is None
                or version is None
                or version.presentation_id != presentation_id
            ):
                raise NotFoundError(version_id)
            updated = replace(presentation, current_version_id=version_id, updated_at=_now())
            self.presentations[presentation_id] = updated
            return updated


class MemoryFileStore:
    """FileStore в памяти. Подписанная ссылка — memory://…?expires=…&sig=… (проверяет verify)."""

    def __init__(self, bucket: str = "pptxgen") -> None:
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.objects[validate_key(key)] = (bytes(data), content_type)

    def get(self, key: str) -> bytes:
        try:
            return self.objects[validate_key(key)][0]
        except KeyError as error:
            raise ObjectNotFoundError(key) from error

    def exists(self, key: str) -> bool:
        return validate_key(key) in self.objects

    def delete(self, key: str) -> None:
        self.objects.pop(validate_key(key), None)


# EICAR хранится в base64, чтобы антивирус на машине разработчика не удалял исходник.
_EICAR = base64.b64decode(
    "WDVPIVAlQEFQWzRcUFpYNTQoUF4pN0NDKTd9JEVJQ0FSLVNUQU5EQVJELUFOVElWSVJVUy1URVNULUZJTEUhJEgrSCo="
)


def eicar_bytes() -> bytes:
    """Тестовая сигнатура EICAR (безопасна, все антивирусы считают её «заражённой»)."""
    return _EICAR


# PNG 1×1 (белый пиксель) — превью фейка: браузер его показывает, CSP пропускает.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)
_PPTX_MAIN = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
_SLIDES = re.compile(r"(\d{1,2})\s*слайд", re.IGNORECASE)
_SLIDE_PART = re.compile(r"ppt/slides/slide(\d+)\.xml")


def minimal_pptx(titles: list[str]) -> bytes:
    """Минимальный OOXML-пакет .pptx (проходит Security Gate): для тестов и e2e, без python-pptx."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN}"/>'
            "</Types>",
        )
        archive.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8"?><p:presentation xmlns:p='
            '"http://schemas.openxmlformats.org/presentationml/2006/main"/>',
        )
        for number, title in enumerate(titles, start=1):
            archive.writestr(
                f"ppt/slides/slide{number}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                f"<slide><title>{escape(title)}</title></slide>",
            )
    return buffer.getvalue()


class FakeLlmClient:
    """Детерминированный llm без сети (тесты backend, e2e frontend, режим C без llm).

    Антивирус находит EICAR в файле по ключу. Задача: генерация даёт .pptx из N слайдов
    (N — из текста «на 5 слайдов», по умолчанию 3) и PNG по слайду в нужных ключах; сценарий 3
    индексирует документы с текстом и отсеивает пустые; правка копирует источник (версия 1 при
    правке загрузки) и создаёт новую версию. Маркер «#budget» в запросе — ошибка
    budget_exceeded, «#fail» — ошибка internal_error.
    """

    def __init__(self, files: Any) -> None:
        self.files = files
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.failure: JobError | None = None  # принудительная ошибка следующих задач

    def scan(self, ctx: RunContext, key: str) -> ScanResult:
        self.calls.append(("scan_file", {"key": key, "job_id": str(ctx.job_id)}))
        if _EICAR in self.files.get(key):
            return ScanResult(verdict="infected", signature="Eicar-Test-Signature", engine="fake")
        return ScanResult(verdict="clean", engine="fake")

    def run_job(self, ctx: RunContext, request: JobRequest) -> Iterator[JobEvent]:
        self.calls.append(("run_job", {"ctx": ctx, "request": request}))
        usage = UsageOut(calls=3, tokens_in=300, tokens_out=120, cost_usd=Decimal("0.0042"))
        yield JobEvent(type="status", stage="plan")
        error = self.failure or self._marker(request.request_text)
        if error is not None:
            yield JobEvent(type="error", error=error, usage=usage)
            return
        if request.scenario == "edit":
            result = self._edit(ctx, request)
        else:
            documents = list(self._documents(request))
            for update in documents:
                yield JobEvent(type="document", document=update)
            if request.scenario == "from_docs" and not any(
                d.status == "indexed" for d in documents
            ):
                failure = JobError(code="no_usable_documents", message="нет пригодных документов")
                yield JobEvent(type="error", error=failure, usage=usage)
                return
            result = self._generate(ctx, request, documents)
        yield JobEvent(type="status", stage="render")
        yield JobEvent(type="result", result=result, usage=usage)

    @staticmethod
    def _marker(text: str) -> JobError | None:
        if "#budget" in text:
            return JobError(code="budget_exceeded", message="бюджет запуска 0.20 USD исчерпан")
        if "#fail" in text:
            return JobError(code="internal_error", message="внутренняя ошибка")
        return None

    def _documents(self, request: JobRequest) -> Iterator[DocumentUpdate]:
        for document in request.documents:
            raw = self.files.get(document.upload_key).decode("utf-8", errors="ignore")
            text = re.sub(r"<[^>]+>|%PDF-[\d.]+|stream|endstream|endobj|obj|%%EOF", " ", raw)
            if len(text.split()) < 5:
                yield DocumentUpdate(id=document.id, status="rejected", reject_reason="no_text")
            else:
                yield DocumentUpdate(id=document.id, status="indexed", language="ru")

    def _publish(
        self, ctx: RunContext, request: JobRequest, version_id: uuid.UUID, titles: list[str]
    ) -> tuple[str, int]:
        key = version_key(ctx.owner_id, request.presentation_id, version_id)
        self.files.put(key, minimal_pptx(titles))
        for number in range(1, len(titles) + 1):
            self.files.put(preview_key(ctx.owner_id, version_id, number), _PNG, "image/png")
        return key, len(titles)

    def _generate(
        self, ctx: RunContext, request: JobRequest, documents: list[DocumentUpdate]
    ) -> JobResult:
        found = _SLIDES.search(request.request_text)
        count = max(1, min(int(found.group(1)) if found else 3, 20))
        title = (request.request_text.strip().splitlines() or ["Презентация"])[0][:60]
        titles = [title or "Презентация", *[f"Слайд {n}" for n in range(2, count + 1)]]
        key, slides = self._publish(ctx, request, request.version_id, titles)
        sources = []
        if request.scenario == "from_docs":
            indexed = [d.id for d in documents if d.status == "indexed"]
            sources = [
                SlideSourceOut(
                    slide_index=n, chunk_id=uuid.uuid5(indexed[0], f"chunk:{n}"), score=0.9
                )
                for n in range(2, slides + 1)
            ]
        version = VersionOut(
            id=request.version_id, file_key=key, slide_count=slides, preview_count=slides
        )
        return JobResult(
            presentation_id=request.presentation_id,
            title=titles[0],
            versions=[version],
            slide_sources=sources,
        )

    def _source_titles(self, key: str | None) -> list[str]:
        """Заголовки слайдов источника правки (заготовка OOXML или настоящий .pptx)."""
        try:
            data = self.files.get(key) if key else b""
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = [n for n in archive.namelist() if _SLIDE_PART.fullmatch(n)]
                names.sort(key=lambda n: int(_SLIDE_PART.fullmatch(n).group(1)))  # type: ignore[union-attr]
                return [
                    re.sub(r"<[^>]+>", " ", archive.read(n).decode("utf-8", "ignore")).strip()[:60]
                    or f"Слайд {i}"
                    for i, n in enumerate(names, start=1)
                ]
        except (KeyError, LookupError, zipfile.BadZipFile, ValueError):
            return ["Исходный слайд"] * 2

    def _edit(self, ctx: RunContext, request: JobRequest) -> JobResult:
        versions = []
        parent = request.parent_version_id
        titles = self._source_titles(request.source_key) or ["Исходный слайд"] * 2
        hashes = [f"h{n}" for n in range(1, len(titles) + 1)]
        if request.source_version_id is not None:  # правка загрузки: версия 1 — копия
            key, slides = self._publish(ctx, request, request.source_version_id, titles)
            versions.append(
                VersionOut(
                    id=request.source_version_id,
                    file_key=key,
                    slide_count=slides,
                    slide_hashes=hashes,
                    preview_count=0,
                )
            )
            parent = request.source_version_id
        key, slides = self._publish(ctx, request, request.version_id, titles)
        operations = [{"op": "set_notes", "slide": 1, "notes": "Заметки (fake)"}]
        versions.append(
            VersionOut(
                id=request.version_id,
                file_key=key,
                parent_version_id=parent,
                operations=operations,
                slide_count=slides,
                slide_hashes=[f"{hashes[0]}x", *hashes[1:]],
                preview_count=slides,
            )
        )
        return JobResult(
            presentation_id=request.presentation_id,
            title=request.title or "Презентация",
            versions=versions,
        )


__all__ = ["FakeLlmClient", "MemoryFileStore", "MemoryRepository", "eicar_bytes", "minimal_pptx"]
