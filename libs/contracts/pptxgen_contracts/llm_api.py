"""HTTP API llm-сервиса: общие модели для llm (сервер) и mcp (клиент).

Схема вызовов (замечания преподавателя, п. 2 и 6): backend → mcp → llm. llm — сервис моделей:
роли и их деплойменты, векторы (dense, sparse BM25, ColBERT), подсчёт токенов, бюджет и учёт
расхода, трейсы генераций. Контекст запуска (run_id, owner_id, бюджет, шаг) llm берёт не из тела
запроса, а из JWT, который подписал mcp после проверки прав у backend.

Входы для чата:
- POST /v1/chat — типизированный вызов (инструмент MCP `chat`);
- POST /v1/chat/completions — совместимый с OpenAI (`model` = имя роли); через шлюз mcp
  им пользуются Deep Agent, RAGAS и DeepEval.
"""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["orchestrator", "slide-writer", "embeddings", "judge"]
CHAT_ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "judge")
ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "embeddings", "judge")
VectorKind = Literal["dense", "sparse", "colbert"]


class RunInfo(BaseModel):
    """Контекст запуска. mcp кладёт его в `ctx` JWT для llm; backend — в `ctx` JWT для mcp
    (без бюджета: бюджет mcp берёт из ответа backend на запрос прав)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    owner_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    budget_usd: Decimal = Field(ge=0, le=100)
    step: str = Field(default="", max_length=120)


class PromptRef(BaseModel):
    """Версия промпта из Langfuse, по которой собран запрос (связь генерации с промптом)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, pattern=r"^[a-z0-9_.-]+$")
    version: int | None = Field(default=None, ge=1)
    label: str = Field(default="", max_length=40)
    source: Literal["langfuse", "bundled"] = "bundled"


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[dict[str, Any]] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # JSON-строка, как у провайдера


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["orchestrator", "slide-writer", "judge"]
    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    response_schema: dict[str, Any] | None = None
    response_schema_name: str = Field(default="response", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=32_000)
    prompt: PromptRef | None = None


class ChatResponse(BaseModel):
    content: str | None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    model: str
    deployment: str = ""
    usage: Usage


class TokensRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["orchestrator", "slide-writer", "embeddings", "judge"]
    texts: list[str] = Field(min_length=1, max_length=1000)


class TokensResponse(BaseModel):
    counts: list[int]
    estimated: bool
    method: str


class UsageSummary(BaseModel):
    run_id: str
    calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    budget_exceeded_calls: int = 0


class ErrorBody(BaseModel):
    """Ошибки llm и mcp: budget_exceeded (402), forbidden (403), rate_limited (429),
    provider_error (502), provider_timeout (504), role_not_configured (503), tool_error (502)."""

    code: str
    message: str


# ---------------------------------------------------------------- векторы


def _dense_only() -> list[VectorKind]:
    return ["dense"]


class EncodeRequest(BaseModel):
    """Векторы для ретривера mcp: документы (index) или запрос (retrieve)."""

    model_config = ConfigDict(extra="forbid")

    texts: list[str] = Field(min_length=1, max_length=256)
    mode: Literal["document", "query"] = "document"
    kinds: list[VectorKind] = Field(default_factory=_dense_only, min_length=1)


class SparseVector(BaseModel):
    indices: list[int]
    values: list[float]


class EncodeResponse(BaseModel):
    dense: list[list[float]] | None = None
    sparse: list[SparseVector] | None = None
    colbert: list[dict[str, Any]] | None = None  # float16 base64 (pptxgen_contracts.vectors)
    model: str = ""
    cached: int = 0  # сколько dense-векторов взято из кэша (без вызова провайдера)
    usage: Usage = Field(default_factory=Usage)


# ---------------------------------------------------------------- общие модели backend ↔ mcp


class IndexChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    job_id: str = Field(min_length=1, max_length=64)
    document_id: str = Field(min_length=1, max_length=64)
    ordinal: int = Field(ge=0)
    tokens: int = Field(ge=0, default=0)
    text: str = Field(min_length=1, max_length=20_000, description="путь заголовков + текст")


class SearchHit(BaseModel):
    chunk_id: str
    score: float


class ScoreItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, pattern=r"^[a-z0-9_.:-]+$")
    value: float = Field(ge=0, le=1)
    comment: str = Field(default="", max_length=2000)


class DatasetItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    input: dict[str, Any]
    expected_output: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class CountResponse(BaseModel):
    count: int
