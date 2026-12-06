"""HTTP API llm-сервиса (раздел 3.4): общие модели для llm (сервер) и backend (клиент).

Есть два входа для моделей:
- POST /v1/chat — простой типизированный вызов для backend (этот модуль);
- POST /v1/chat/completions — совместимый с OpenAI, для LangChain, LangGraph, Deep Agents,
  RAGAS и DeepEval: в поле `model` передаётся имя роли, контекст запуска — в заголовках.
"""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["orchestrator", "slide-writer", "embeddings", "judge"]
CHAT_ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "judge")
ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "embeddings", "judge")

# Заголовки контекста запуска для OpenAI-совместимого входа.
HEADER_RUN_ID = "X-Run-Id"
HEADER_OWNER_ID = "X-Owner-Id"
HEADER_BUDGET_USD = "X-Budget-Usd"
HEADER_STEP = "X-Step"


class RunInfo(BaseModel):
    """Контекст запуска, который backend передаёт с каждым вызовом (RunContext)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    owner_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    budget_usd: Decimal = Field(ge=0, le=100)
    step: str = Field(default="", max_length=120)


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
    run: RunInfo


class ChatResponse(BaseModel):
    content: str | None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    model: str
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


class ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    arguments: dict[str, Any] = Field(default_factory=dict)
    run: RunInfo


class ToolResponse(BaseModel):
    name: str
    result: dict[str, Any]


class ErrorBody(BaseModel):
    """Ошибки llm: budget_exceeded (402), rate_limited (429), provider_error (502),
    provider_timeout (504), role_not_configured (503), tool_error (502)."""

    code: str
    message: str


# ---------------------------------------------------------------- векторы и поиск (этап 5)


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: list[str] = Field(min_length=1, max_length=256)
    mode: Literal["document", "query"] = "document"
    run: RunInfo


class EmbedResponse(BaseModel):
    vectors: list[list[float]]
    model: str
    usage: Usage


class IndexChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    job_id: str = Field(min_length=1, max_length=64)
    document_id: str = Field(min_length=1, max_length=64)
    ordinal: int = Field(ge=0)
    tokens: int = Field(ge=0, default=0)
    text: str = Field(min_length=1, max_length=20_000, description="путь заголовков + текст")


class IndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunks: list[IndexChunk] = Field(min_length=1, max_length=2000)
    replace_documents: bool = Field(
        default=False,
        description="после записи удалить прочие точки этих документов (переиндексация)",
    )
    run: RunInfo


class IndexResponse(BaseModel):
    indexed: int
    deleted: int = 0
    usage: Usage


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000)
    job_id: str = Field(min_length=1, max_length=64)
    top_k: int = Field(default=20, ge=1, le=100)
    prefetch_k: int = Field(default=50, ge=1, le=500)
    strategy: Literal["hybrid_colbert", "hybrid", "dense", "sparse"] = "hybrid_colbert"
    run: RunInfo


class SearchHit(BaseModel):
    chunk_id: str
    score: float


class SearchResponse(BaseModel):
    results: list[SearchHit]
    strategy: str
    usage: Usage


# ---------------------------------------------------------------- оценка (этап 11)


class ScoreItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, pattern=r"^[a-z0-9_.:-]+$")
    value: float = Field(ge=0, le=1)
    comment: str = Field(default="", max_length=2000)


class ScoresRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scores: list[ScoreItem] = Field(min_length=1, max_length=200)
    run: RunInfo


class DatasetItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    input: dict[str, Any]
    expected_output: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class DatasetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    items: list[DatasetItemIn] = Field(min_length=1, max_length=1000)


class CountResponse(BaseModel):
    count: int
