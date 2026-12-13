"""HTTP API сервиса llm (Core Engine, карта уровня 1, блок 5).

backend → llm, JWT подписан ключом backend (aud=llm):
- POST /v1/jobs — запуск задачи (scope «jobs»). Контекст запуска — owner_id, run_id, job_id,
  бюджет — llm берёт из `ctx` токена, а не из тела. Тело — сценарий, ключи файлов и заранее
  выданные backend id презентации и версий. Ответ — поток событий NDJSON (по строке JSON на
  событие): статусы, итоги Quality Gate по документам, в конце `result` или `error`.
  Повторный запуск той же задачи (тот же job_id и run_id) продолжает граф с последнего
  чекпоинта в базе checkpoints.
- POST /v1/tools/scan_file — антивирус загрузки до запуска задачи (scope «scan»):
  backend → llm → mcp `scan_file` (раздел 4.1, шаг 7).

Записи в базу app (версии, slide_sources, документы, итог задачи) по событиям делает backend:
у llm нет доступа к базе app и к SeaweedFS — файлы читает и пишет mcp.
"""

import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SCOPE_JOBS = "jobs"  # backend/worker → llm: запуск задачи
SCOPE_SCAN = "scan"  # backend → llm: антивирус загрузки

Scenario = Literal["generate", "edit", "from_docs"]
Engine = Literal["graph", "agent"]

_ID = r"^[A-Za-z0-9_.:-]+$"
_OWNER = r"^[A-Za-z0-9_-]+$"


class RunInfo(BaseModel):
    """Контекст запуска в `ctx` JWT: backend → llm и llm → mcp, llm → models."""

    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(min_length=1, max_length=64, pattern=_OWNER)
    run_id: str = Field(min_length=1, max_length=64, pattern=_ID)
    job_id: str = Field(min_length=1, max_length=64, pattern=_ID)
    budget_usd: Decimal = Field(ge=0, le=100)
    step: str = Field(default="", max_length=120)


class JobDocument(BaseModel):
    """Загрузка задачи, прошедшая Security Gate и антивирус."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    filename: str = Field(min_length=1, max_length=255)
    media_type: str = Field(max_length=120)
    upload_key: str = Field(min_length=1, max_length=512)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario: Scenario
    engine: Engine = "graph"
    request_text: str = Field(max_length=20_000)
    documents: list[JobDocument] = Field(default_factory=list, max_length=10)
    # Куда писать результат: id выдаёт backend, ключ версии — versions/<owner>/<pres>/<ver>.pptx.
    presentation_id: uuid.UUID
    version_id: uuid.UUID
    # Сценарий 2: источник правки — загруженный .pptx (тогда source_version_id — id версии 1,
    # копии загрузки) или текущая версия сохранённой презентации (parent_version_id).
    source_key: str | None = Field(default=None, max_length=512)
    source_version_id: uuid.UUID | None = None
    parent_version_id: uuid.UUID | None = None
    title: str | None = Field(default=None, max_length=120)


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=512)


class ScanResult(BaseModel):
    verdict: Literal["clean", "infected"]
    signature: str | None = None
    engine: str = ""


# ---------------------------------------------------------------- итог задачи


class VersionOut(BaseModel):
    id: uuid.UUID
    file_key: str
    parent_version_id: uuid.UUID | None = None
    operations: list[dict[str, Any]] = Field(default_factory=list)
    slide_count: int = 0
    slide_hashes: list[str] = Field(default_factory=list)
    preview_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class SlideSourceOut(BaseModel):
    slide_index: int = Field(ge=1)  # с 1
    chunk_id: uuid.UUID
    score: float = 0.0


class UsageOut(BaseModel):
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)


class JobResult(BaseModel):
    presentation_id: uuid.UUID
    title: str
    # Версии в порядке создания: при правке загруженного .pptx первая — копия загрузки.
    versions: list[VersionOut] = Field(min_length=1)
    slide_sources: list[SlideSourceOut] = Field(default_factory=list)


# Причины, по которым Quality Gate llm отсеивает документ (текст — для пользователя в backend).
REJECT_REASONS = {
    "encrypted": "файл защищён паролем",
    "broken": "файл повреждён",
    "empty": "в документе нет текста",
    "too_many_pages": "слишком много страниц",
    "unsupported_format": "формат не поддерживается",
    "parse_failed": "не удалось разобрать документ",
    "no_text": "скан без распознанного текста",
    "language": "язык документа не поддерживается",
    "duplicate": "такой документ уже загружен",
}


class DocumentUpdate(BaseModel):
    """Итог Quality Gate по документу сценария 3."""

    id: uuid.UUID
    status: Literal["parsed", "indexed", "rejected"]
    reject_reason: str | None = None
    language: str | None = None
    parsed_key: str | None = None


class JobError(BaseModel):
    code: str
    message: str


class JobEvent(BaseModel):
    """Одна строка потока POST /v1/jobs."""

    type: Literal["status", "document", "result", "error"]
    stage: str = ""  # status: ingest, plan, slide:3, build, render …
    document: DocumentUpdate | None = None
    result: JobResult | None = None
    error: JobError | None = None
    usage: UsageOut | None = None  # в result и error: итог расхода запуска
