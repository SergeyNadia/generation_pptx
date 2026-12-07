"""Четыре порта ядра backend (раздел 3.7): ModelClient, Repository, FileStore, RunContext.

Ядро зависит только от этих интерфейсов. Реализации лежат в app/adapters:
- Repository: SqlRepository (Postgres) и MemoryRepository (фейк для тестов и режима C);
- FileStore: S3FileStore (SeaweedFS) и MemoryFileStore;
- ModelClient: McpModelClient (шлюз mcp) и FakeModelClient.
Одни и те же контрактные тесты проходят и фейк, и настоящую реализацию.

Все методы Repository принимают owner_id и не видят чужих данных: get → None, update → NotFound.
"""

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from pptxgen_contracts.gateway_api import PromptOut
from pptxgen_contracts.llm_api import (
    ChatResponse,
    DatasetItemIn,
    IndexChunk,
    ScoreItem,
    SearchHit,
    UsageSummary,
)

# ---------------------------------------------------------------- ошибки


class NotFoundError(LookupError):
    """Объекта нет или он принадлежит другому владельцу (наружу это неотличимо)."""


class AlreadyExistsError(ValueError):
    """Нарушена уникальность (например, логин уже занят)."""


# ---------------------------------------------------------------- записи


@dataclass(frozen=True)
class UserRecord:
    id: uuid.UUID
    owner_id: str
    login: str
    password_hash: str
    is_active: bool
    created_at: datetime


@dataclass(frozen=True)
class JobRecord:
    id: uuid.UUID
    owner_id: str
    status: str
    scenario: str | None
    router_outcome: str | None
    request_text: str
    error: str | None
    run_id: uuid.UUID | None
    presentation_id: uuid.UUID | None
    cost_usd: Decimal
    tokens_in: int
    tokens_out: int
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    engine: str = "graph"  # graph — граф LangGraph, agent — Deep Agent (этап 7b)


@dataclass(frozen=True)
class DocumentRecord:
    id: uuid.UUID
    owner_id: str
    job_id: uuid.UUID
    filename: str
    media_type: str
    size_bytes: int
    sha256: str
    upload_key: str
    parsed_key: str | None
    status: str
    reject_reason: str | None
    language: str | None
    created_at: datetime


@dataclass(frozen=True)
class PresentationRecord:
    id: uuid.UUID
    owner_id: str
    title: str
    current_version_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class VersionRecord:
    id: uuid.UUID
    owner_id: str
    presentation_id: uuid.UUID
    version_no: int
    parent_version_id: uuid.UUID | None
    job_id: uuid.UUID | None
    file_key: str
    operations: list[dict[str, Any]]
    slide_count: int
    slide_hashes: list[str]
    created_at: datetime
    preview_count: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NewDocument:
    filename: str
    media_type: str
    size_bytes: int
    sha256: str
    upload_key: str
    status: str = "uploaded"


@dataclass(frozen=True)
class NewChunk:
    """Чанк документа; id детерминирован (документ + порядковый номер + хэш текста):
    повторная обработка того же документа даёт те же id в Postgres и в Qdrant."""

    id: uuid.UUID
    ordinal: int
    text: str
    heading_path: tuple[str, ...] = ()
    pages: tuple[int, ...] = ()
    element_type: str = "text"
    language: str | None = None
    token_count: int = 0
    text_hash: str = ""


@dataclass(frozen=True)
class ChunkRecord:
    id: uuid.UUID
    owner_id: str
    document_id: uuid.UUID
    job_id: uuid.UUID
    ordinal: int
    text: str
    heading_path: list[str]
    pages: list[int]
    element_type: str
    language: str | None
    token_count: int
    text_hash: str
    created_at: datetime


@dataclass(frozen=True)
class SlideSourceRecord:
    slide_index: int  # с 1
    chunk_id: uuid.UUID
    score: float = 0.0


@dataclass(frozen=True)
class NewVersion:
    file_key: str
    id: uuid.UUID | None = None  # задаётся заранее, когда ключ файла содержит id версии
    parent_version_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    operations: tuple[dict[str, Any], ...] = ()
    slide_count: int = 0
    slide_hashes: tuple[str, ...] = ()


JOB_UPDATABLE = frozenset(
    {
        "status",
        "engine",
        "scenario",
        "router_outcome",
        "request_text",
        "error",
        "run_id",
        "presentation_id",
        "cost_usd",
        "tokens_in",
        "tokens_out",
        "started_at",
        "finished_at",
    }
)
DOCUMENT_UPDATABLE = frozenset({"status", "reject_reason", "parsed_key", "language"})


# ---------------------------------------------------------------- RunContext


@dataclass(frozen=True)
class RunContext:
    """Контекст запуска: уходит в mcp в JWT с каждым вызовом (раздел 3.3, 4.1 п. 8)."""

    owner_id: str
    run_id: uuid.UUID
    job_id: uuid.UUID
    budget_usd: Decimal
    step: str = ""

    def at(self, step: str) -> "RunContext":
        return replace(self, step=step)


# ---------------------------------------------------------------- порты


class Repository(Protocol):
    # пользователи
    def create_user(self, login: str, password_hash: str, owner_id: str) -> UserRecord: ...
    def get_user_by_login(self, login: str) -> UserRecord | None: ...
    def get_user_by_owner(self, owner_id: str) -> UserRecord | None: ...

    # задачи
    def create_job(
        self, owner_id: str, request_text: str, job_id: uuid.UUID | None = None
    ) -> JobRecord: ...
    def get_job(self, owner_id: str, job_id: uuid.UUID) -> JobRecord | None: ...
    def list_jobs(self, owner_id: str, limit: int = 50) -> list[JobRecord]: ...
    def update_job(self, owner_id: str, job_id: uuid.UUID, /, **changes: Any) -> JobRecord: ...

    # документы
    def add_document(
        self, owner_id: str, job_id: uuid.UUID, doc: NewDocument
    ) -> DocumentRecord: ...
    def list_documents(self, owner_id: str, job_id: uuid.UUID) -> list[DocumentRecord]: ...
    def update_document(
        self, owner_id: str, document_id: uuid.UUID, /, **changes: Any
    ) -> DocumentRecord: ...

    # презентации и версии
    # ── связь «слайд → чанки» (сценарий 3, для проверки привязки и RAGAS)
    def add_slide_sources(
        self, owner_id: str, version_id: uuid.UUID, sources: list[SlideSourceRecord]
    ) -> None: ...
    def list_slide_sources(
        self, owner_id: str, version_id: uuid.UUID
    ) -> list[SlideSourceRecord]: ...

    # ── чанки (тексты; векторы тех же id — в Qdrant)
    def replace_chunks(
        self, owner_id: str, document_id: uuid.UUID, chunks: list[NewChunk]
    ) -> list[ChunkRecord]:
        """Чанки документа становятся ровно такими: лишние удаляются, совпадающие по id
        остаются, новые добавляются. Документ чужого владельца — NotFoundError."""
        ...

    def list_chunks(self, owner_id: str, job_id: uuid.UUID) -> list[ChunkRecord]: ...
    def get_chunks(
        self, owner_id: str, job_id: uuid.UUID, chunk_ids: list[uuid.UUID]
    ) -> list[ChunkRecord]:
        """Только свои чанки этой задачи; порядок — как в chunk_ids, отсутствующие пропущены."""
        ...

    def create_presentation(self, owner_id: str, title: str) -> PresentationRecord: ...
    def get_presentation(
        self, owner_id: str, presentation_id: uuid.UUID
    ) -> PresentationRecord | None: ...
    def list_presentations(self, owner_id: str, limit: int = 50) -> list[PresentationRecord]: ...
    def add_version(
        self, owner_id: str, presentation_id: uuid.UUID, version: NewVersion
    ) -> VersionRecord: ...
    def get_version(self, owner_id: str, version_id: uuid.UUID) -> VersionRecord | None: ...
    def set_version_report(
        self, owner_id: str, version_id: uuid.UUID, preview_count: int, warnings: list[str]
    ) -> VersionRecord: ...
    def list_versions(self, owner_id: str, presentation_id: uuid.UUID) -> list[VersionRecord]: ...
    def set_current_version(
        self, owner_id: str, presentation_id: uuid.UUID, version_id: uuid.UUID
    ) -> PresentationRecord: ...


class FileStore(Protocol):
    def put(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...


class BudgetExceededError(Exception):
    """llm отказал: бюджет запуска исчерпан (задача завершается с ошибкой, раздел 4.7)."""


class ModelServiceError(Exception):
    """llm или провайдер недоступны либо вернули ошибку."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.status = status


class ModelClient(Protocol):
    """Все обращения к моделям, инструментам, поиску, промптам и трейсам — через mcp
    (замечания преподавателя, п. 2): backend → mcp → llm. Права на каждую операцию mcp
    спрашивает у backend (/internal/authz/check), бюджет запуска передаёт в llm сам.

    Модель выбирается только по роли; base_url, модель и ключ знает llm.
    """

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
    ) -> ChatResponse: ...

    def call_tool(
        self, ctx: RunContext, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]: ...

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]: ...

    # Промпты из Langfuse (замечание п. 7): None — промпта нет, берётся встроенный текст.
    def get_prompt(self, ctx: RunContext, name: str) -> PromptOut | None: ...

    # Векторы и поиск: backend передаёт тексты, ретривер mcp считает векторы через llm и
    # работает с Qdrant (замечание п. 8).
    def embed(
        self, ctx: RunContext, texts: list[str], mode: str = "document"
    ) -> list[list[float]]: ...

    def index_chunks(
        self, ctx: RunContext, chunks: list[IndexChunk], *, replace_documents: bool = False
    ) -> int: ...

    def search_chunks(
        self,
        ctx: RunContext,
        query: str,
        job_id: str,
        *,
        top_k: int = 20,
        strategy: str = "hybrid_colbert",
    ) -> list[SearchHit]: ...

    # Оценка (этап 11): оценки запуска и датасеты кейсов — в Langfuse через llm.
    def scores(self, ctx: RunContext, items: list[ScoreItem]) -> int: ...
    def push_dataset(self, name: str, items: list[DatasetItemIn]) -> int: ...

    def usage(self, ctx: RunContext) -> UsageSummary: ...

    def finish_run(self, ctx: RunContext) -> UsageSummary: ...
