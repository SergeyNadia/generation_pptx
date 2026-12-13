"""HTTP API сервиса models: все модели проекта за одним входом (карта уровня 1, блок 9).

Вызывает только llm (Core Engine), JWT подписан ключом llm (aud=models, scope «models»).
llm называет только роль; модель, ключ, реплика и провайдер — настройка models. models не
хранит состояния: бюджет запуска и учёт расхода ведёт llm (база llm), models возвращает
usage и cost_usd каждого вызова.

- POST /v1/chat — типизированный вызов роли (план, слайд, Editor-агент, судья);
- POST /v1/chat/completions — совместимый с OpenAI (`model` = имя роли): Deep Agent,
  RAGAS и DeepEval в llm подключаются через base_url;
- POST /v1/tokens — токены токенайзером роли;
- POST /v1/encode — векторы dense (модель эмбеддингов), sparse BM25 и ColBERT.
"""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["orchestrator", "slide-writer", "embeddings", "judge"]
CHAT_ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "judge")
ROLES: tuple[str, ...] = ("orchestrator", "slide-writer", "embeddings", "judge")
VectorKind = Literal["dense", "sparse", "colbert"]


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


class ErrorBody(BaseModel):
    """Ошибки сервисов: budget_exceeded (402), forbidden (403), rate_limited (429),
    provider_error (502), provider_timeout (504), role_not_configured (503), tool_error (502)."""

    code: str
    message: str


# ---------------------------------------------------------------- векторы


def _dense_only() -> list[VectorKind]:
    return ["dense"]


class EncodeRequest(BaseModel):
    """Векторы для llm: чанки документов (document) или запрос слайда (query)."""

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
