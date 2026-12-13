"""Контракты mcp: инструменты, Retriever и проверка доступа (карта уровня 1, блок 4; схема 3.4).

llm → mcp: все операции с файлами, поиском и инструментами — инструменты MCP (Streamable HTTP,
путь /mcp). mcp принимает только токены llm: aud=mcp, sub=owner_id, scope «tools» (у прогона
оценки ещё «eval»), ctx = RunInfo (owner_id, run_id, job_id, шаг).

mcp → backend: mcp не решает сам, разрешено ли действие. На каждую операцию он спрашивает
backend (POST /internal/authz/check, JWT mcp, scope «authz»): владелец активен, задача
queued или running с тем же run_id, действие разрешено сценарием, ключи файлов свои.
Решение кэшируется: allow — на ttl_s, deny — на несколько секунд; backend недоступен — отказ.

mcp не вызывает модели: векторы чанков и запросов считает models по запросу llm, а Retriever
только пишет точки в Qdrant и ищет по ним.
"""

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pptxgen_contracts.models_api import SparseVector

SCOPE_TOOLS = "tools"  # llm → mcp: инструменты задачи
SCOPE_EVAL = "eval"  # прогон оценки в llm: инструменты без задачи пользователя
SCOPE_AUTHZ = "authz"  # mcp → backend: запрос прав
SCOPE_MODELS = "models"  # llm → models

# Инструмент → действие, о котором mcp спрашивает backend.
TOOL_ACTIONS = {
    "scan_file": "tool.scan_file",
    "parse_document": "tool.parse_document",
    "render_preview": "tool.render_preview",
    "check_pptx": "tool.check_pptx",
    "build_pptx": "tool.build_pptx",
    "inspect_pptx": "tool.inspect_pptx",
    "edit_pptx": "tool.edit_pptx",
    "find_image": "tool.find_image",
    "index_chunks": "rag.index",
    "search_chunks": "rag.search",
    "check_prompt": "eval.check_prompt",
    "put_eval_file": "eval.put_file",
}
ACTION_INDEX = TOOL_ACTIONS["index_chunks"]
ACTION_SEARCH = TOOL_ACTIONS["search_chunks"]
ACTION_CHECK_PROMPT = TOOL_ACTIONS["check_prompt"]

# Разделы хранилища, ключи которых инструмент может получить на вход (чтение или запись).
KEY_SECTIONS: dict[str, tuple[str, ...]] = {
    "scan_file": ("uploads",),
    "parse_document": ("uploads",),
    "render_preview": ("versions",),
    "check_pptx": ("versions", "previews"),
    "build_pptx": ("versions", "images"),
    "inspect_pptx": ("uploads", "versions"),
    "edit_pptx": ("versions", "images"),
}


class AuthzRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    action: str = Field(min_length=1, max_length=80, pattern=r"^[a-z_.:-]+$")
    run_id: str | None = Field(default=None, max_length=64)
    job_id: str | None = Field(default=None, max_length=64)
    keys: list[str] = Field(default_factory=list, max_length=50)
    eval: bool = False  # у вызывающего было право eval (прогон оценки)


class AuthzDecision(BaseModel):
    allow: bool
    reason: str = ""
    ttl_s: int = Field(default=30, ge=0, le=600)


# ---------------------------------------------------------------- Retriever


Strategy = Literal["hybrid_colbert", "hybrid", "dense", "sparse"]


class IndexPoint(BaseModel):
    """Чанк для index_chunks: текст и метаданные идут в payload точки, три вектора — от models."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    job_id: str = Field(min_length=1, max_length=64)
    document_id: str = Field(min_length=1, max_length=64)
    ordinal: int = Field(ge=0)
    tokens: int = Field(ge=0, default=0)
    text: str = Field(min_length=1, max_length=20_000, description="чистый текст для слайда")
    source: str = Field(default="", max_length=255, description="имя файла")
    headings: list[str] = Field(default_factory=list, max_length=8)
    pages: list[int] = Field(default_factory=list, max_length=64)
    element_type: str = Field(default="text", max_length=20)
    language: str | None = Field(default=None, max_length=8)
    dense: list[float] = Field(min_length=1)
    sparse: SparseVector
    colbert: dict[str, Any]  # float16 base64 (pptxgen_contracts.vectors.encode_matrix)


class QueryVectors(BaseModel):
    """Векторы запроса для search_chunks: стратегия определяет, какие нужны."""

    model_config = ConfigDict(extra="forbid")

    dense: list[float] | None = None
    sparse: SparseVector | None = None
    colbert: dict[str, Any] | None = None


class SearchHit(BaseModel):
    chunk_id: str
    score: float
    document_id: str = ""
    text: str = ""
    source: str = ""
    headings: list[str] = Field(default_factory=list)
    pages: list[int] = Field(default_factory=list)
    tokens: int = 0


class IndexResult(BaseModel):
    indexed: int
    deleted: int = 0


class SearchResult(BaseModel):
    results: list[SearchHit]
    strategy: str
    cached: bool = False


# ---------------------------------------------------------------- ошибки инструментов


_TOOL_ERROR = re.compile(r"^(?:Error executing tool [\w-]+: )?([a-z_]+): (.*)$", re.DOTALL)


def parse_tool_error(text: str) -> tuple[str, str]:
    """Код и причина из ошибки инструмента mcp («<код>: <причина>»; SDK добавляет префикс
    «Error executing tool <имя>: »). Нераспознанный текст — tool_error."""
    match = _TOOL_ERROR.match(text.strip())
    if match is None:
        return "tool_error", text.strip()[:500]
    return match.group(1), match.group(2)[:500]


# Файлы кейсов датасета оценки, которые mcp put_eval_file кладёт в uploads/ (только право eval).
EVAL_FILE_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
}
MAX_EVAL_FILE_BYTES = 20 * 1024 * 1024
