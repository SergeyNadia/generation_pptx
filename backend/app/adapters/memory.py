"""Фейки портов: MemoryRepository, MemoryFileStore, FakeModelClient.

Нужны для юнит-тестов, разработки frontend на моках и режима внедрения C. Поведение
совпадает с настоящими реализациями — это проверяют контрактные тесты.
"""

import base64
import hashlib
import io
import json
import math
import re
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pptxgen_contracts.fake_schema import Hints, instance
from pptxgen_contracts.gateway_api import PromptOut
from pptxgen_contracts.llm_api import (
    ChatResponse,
    DatasetItemIn,
    IndexChunk,
    ScoreItem,
    SearchHit,
    Usage,
    UsageSummary,
)
from pptxgen_contracts.parsed import ParsedElement, ParsedElements, elements_key

from app.adapters.s3_filestore import ObjectNotFoundError
from app.core.keys import validate_key
from app.core.ports import (
    DOCUMENT_UPDATABLE,
    JOB_UPDATABLE,
    AlreadyExistsError,
    ChunkRecord,
    DocumentRecord,
    JobRecord,
    NewChunk,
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
        self.chunks: dict[uuid.UUID, ChunkRecord] = {}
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
            for item in sources:
                chunk = self.chunks.get(item.chunk_id)
                if chunk is None or chunk.owner_id != owner_id:
                    raise NotFoundError(item.chunk_id)
            unique = {(s.slide_index, s.chunk_id): s for s in sources}
            self.slide_sources[version_id] = sorted(
                unique.values(), key=lambda s: (s.slide_index, str(s.chunk_id))
            )

    def list_slide_sources(self, owner_id: str, version_id: uuid.UUID) -> list[SlideSourceRecord]:
        if self.get_version(owner_id, version_id) is None:
            return []
        return list(self.slide_sources.get(version_id, []))

    # ── чанки
    def replace_chunks(
        self, owner_id: str, document_id: uuid.UUID, chunks: list[NewChunk]
    ) -> list[ChunkRecord]:
        with self._lock:
            doc = self.documents.get(document_id)
            if doc is None or doc.owner_id != owner_id:
                raise NotFoundError(document_id)
            if len({c.ordinal for c in chunks}) != len(chunks):
                raise AlreadyExistsError("повтор ordinal в чанках документа")
            wanted = {c.id for c in chunks}
            for chunk_id in [k for k, v in self.chunks.items() if v.document_id == document_id]:
                if chunk_id not in wanted:
                    del self.chunks[chunk_id]
            records = []
            for chunk in chunks:
                existing = self.chunks.get(chunk.id)
                if existing is not None and existing.document_id != document_id:
                    raise AlreadyExistsError(f"чанк {chunk.id} принадлежит другому документу")
                record = ChunkRecord(
                    id=chunk.id,
                    owner_id=owner_id,
                    document_id=document_id,
                    job_id=doc.job_id,
                    ordinal=chunk.ordinal,
                    text=chunk.text,
                    heading_path=list(chunk.heading_path),
                    pages=list(chunk.pages),
                    element_type=chunk.element_type,
                    language=chunk.language,
                    token_count=chunk.token_count,
                    text_hash=chunk.text_hash,
                    created_at=existing.created_at if existing else _now(),
                )
                self.chunks[chunk.id] = record
                records.append(record)
            return sorted(records, key=lambda r: r.ordinal)

    def list_chunks(self, owner_id: str, job_id: uuid.UUID) -> list[ChunkRecord]:
        own = [c for c in self.chunks.values() if c.owner_id == owner_id and c.job_id == job_id]
        order = {d.id: d.created_at for d in self.documents.values()}
        return sorted(
            own,
            key=lambda c: (order.get(c.document_id, c.created_at), str(c.document_id), c.ordinal),
        )

    def get_chunks(
        self, owner_id: str, job_id: uuid.UUID, chunk_ids: list[uuid.UUID]
    ) -> list[ChunkRecord]:
        result = []
        for chunk_id in chunk_ids:
            chunk = self.chunks.get(chunk_id)
            if chunk is not None and chunk.owner_id == owner_id and chunk.job_id == job_id:
                result.append(chunk)
        return result

    # ── презентации и версии
    def create_presentation(self, owner_id: str, title: str) -> PresentationRecord:
        now = _now()
        record = PresentationRecord(uuid.uuid4(), owner_id, title, None, now, now)
        self.presentations[record.id] = record
        return record

    def get_presentation(
        self, owner_id: str, presentation_id: uuid.UUID
    ) -> PresentationRecord | None:
        record = self.presentations.get(presentation_id)
        return record if record is not None and record.owner_id == owner_id else None

    def list_presentations(self, owner_id: str, limit: int = 50) -> list[PresentationRecord]:
        own = [p for p in self.presentations.values() if p.owner_id == owner_id]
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


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_FAKE_DIM = 64


def _stems(text: str) -> set[str]:
    """Грубая «основа» для фейка: первые 5 букв слова (настоящий стемминг — в llm)."""
    return {word[:5] for word in _WORD.findall(text.lower().replace("ё", "е")) if len(word) > 2}


class FakeModelClient:
    """Детерминированный ModelClient без сети: scan_file находит EICAR в файле по ключу,
    поиск — пересечение «основ» слов в пределах owner_id и job_id."""

    def __init__(self, files: Any) -> None:
        self.files = files
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.index: dict[tuple[str, str], dict[str, IndexChunk]] = {}
        self.scored: list[tuple[str, str, float]] = []
        self.datasets: dict[str, dict[str, DatasetItemIn]] = {}
        self.prompts: dict[str, str] = {}  # «Langfuse»: имя промпта → текст production

    def embed(self, ctx: RunContext, texts: list[str], mode: str = "document") -> list[list[float]]:
        self.calls.append((ctx.step, "embed", {"count": len(texts), "mode": mode}))
        vectors = []
        for text in texts:
            values = [0.0] * _FAKE_DIM
            for stem in _stems(text) or {"∅"}:
                digest = hashlib.blake2b(stem.encode(), digest_size=4).digest()
                values[int.from_bytes(digest, "little") % _FAKE_DIM] += 1.0
            norm = math.sqrt(sum(v * v for v in values)) or 1.0
            vectors.append([v / norm for v in values])
        return vectors

    def scores(self, ctx: RunContext, items: list[ScoreItem]) -> int:
        self.scored.extend((str(ctx.run_id), i.name, i.value) for i in items)
        return len(items)

    def push_dataset(self, name: str, items: list[DatasetItemIn]) -> int:
        self.datasets.setdefault(name, {}).update({i.id: i for i in items})
        return len(items)

    def index_chunks(
        self, ctx: RunContext, chunks: list[IndexChunk], *, replace_documents: bool = False
    ) -> int:
        self.calls.append(
            (ctx.step, "index_chunks", {"count": len(chunks), "replace": replace_documents})
        )
        for chunk in chunks:
            self.index.setdefault((ctx.owner_id, chunk.job_id), {})[chunk.chunk_id] = chunk
        if replace_documents:
            keep = {c.chunk_id for c in chunks}
            documents = {(c.job_id, c.document_id) for c in chunks}
            for job_id, document_id in documents:
                points = self.index.get((ctx.owner_id, job_id), {})
                for chunk_id in [
                    k for k, v in points.items() if v.document_id == document_id and k not in keep
                ]:
                    del points[chunk_id]
        return len(chunks)

    def search_chunks(
        self,
        ctx: RunContext,
        query: str,
        job_id: str,
        *,
        top_k: int = 20,
        strategy: str = "hybrid_colbert",
    ) -> list[SearchHit]:
        self.calls.append((ctx.step, "search_chunks", {"query": query, "strategy": strategy}))
        wanted = _stems(query)
        scored = []
        for chunk in self.index.get((ctx.owner_id, job_id), {}).values():
            overlap = len(wanted & _stems(chunk.text))
            if overlap:
                scored.append(SearchHit(chunk_id=chunk.chunk_id, score=overlap / len(wanted)))
        scored.sort(key=lambda hit: (-hit.score, hit.chunk_id))
        return scored[:top_k]

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((ctx.step, name, arguments))
        if name == "scan_file":
            data = self.files.get(arguments["key"])
            if _EICAR in data:
                return {"verdict": "infected", "signature": "Eicar-Test-Signature"}
            return {"verdict": "clean", "signature": None}
        if name == "parse_document":
            return self._parse(arguments["key"], arguments["document_id"])
        if name == "render_preview":
            return self._render(arguments["key"])
        raise NotImplementedError(f"инструмент {name} появится на следующих этапах")

    def _render(self, key: str) -> dict[str, Any]:
        """Фейковый рендер: по PNG на слайд (белый кадр с рамкой) в previews/<owner>/<версия>/."""
        from PIL import Image, ImageDraw
        from pptx import Presentation

        parts = key.split("/")
        owner, version = parts[1], parts[-1].rsplit(".", 1)[0]
        count = len(Presentation(io.BytesIO(self.files.get(key))).slides)
        keys = []
        for number in range(1, count + 1):
            image = Image.new("RGB", (320, 240), "white")
            ImageDraw.Draw(image).rectangle((10, 10, 310, 230), outline="black")
            buffer = io.BytesIO()
            image.save(buffer, "PNG")
            target = f"previews/{owner}/{version}/{number:03d}.png"
            self.files.put(target, buffer.getvalue(), "image/png")
            keys.append(target)
        return {"keys": keys, "slides": count}

    def _parse(self, key: str, document_id: str) -> dict[str, Any]:
        """Фейковый разбор: текст файла без тегов, абзацы по пустым строкам — как элементы."""
        owner = key.split("/")[1]
        raw = self.files.get(key).decode("utf-8", errors="ignore")
        text = raw.removeprefix("%PDF-1.7")
        if key.endswith((".html", ".htm")):  # теги — только у HTML; в PDF «<» — это текст
            text = re.sub(r"<[^>]+>", "\n", text)
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if not paragraphs:
            return {"status": "rejected", "reason": "empty"}
        elements = ParsedElements(
            document_id=document_id,
            elements=[
                ParsedElement(type="text", text=p, headings=["Документ"]) for p in paragraphs
            ],
        )
        target = elements_key(owner, document_id)
        self.files.put(target, elements.model_dump_json().encode(), "application/json")
        kind = key.rsplit(".", 1)[-1]
        return {
            "status": "ok",
            "kind": kind,
            "stats": {"text_chars": sum(len(p) for p in paragraphs)},
            "parsed_key": f"parsed/{owner}/{document_id}.json",
            "elements_key": target,
        }

    def chat(
        self,
        ctx: RunContext,
        role: str,
        messages: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
        schema_name: str = "response",
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        prompt: dict[str, Any] | None = None,
    ) -> ChatResponse:
        self.calls.append((ctx.step, f"chat:{role}", {"messages": messages, "prompt": prompt}))
        if response_schema is None:
            return ChatResponse(content=f"[fake:{role}]", model=f"fake/{role}", usage=Usage())
        # как llm в режиме fake: минимальный валидный по схеме ответ, число слайдов — из запроса
        request = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        content = json.dumps(instance(response_schema, Hints(request)), ensure_ascii=False)
        return ChatResponse(content=content, model=f"fake/{role}", usage=Usage())

    def get_prompt(self, ctx: RunContext, name: str) -> PromptOut | None:
        """Промпты из «Langfuse» фейка: prompts[имя] = текст (тесты); иначе встроенные."""
        text = self.prompts.get(name)
        if text is None:
            return None
        return PromptOut(found=True, name=name, text=text, version=1, label="production")

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]:
        return [max(1, len(text) // 3) if text else 0 for text in texts]

    def usage(self, ctx: RunContext) -> UsageSummary:
        return UsageSummary(
            run_id=str(ctx.run_id), calls=0, tokens_in=0, tokens_out=0, cost_usd=Decimal(0)
        )

    def finish_run(self, ctx: RunContext) -> UsageSummary:
        return self.usage(ctx)


__all__ = ["FakeModelClient", "MemoryFileStore", "MemoryRepository", "eicar_bytes"]
