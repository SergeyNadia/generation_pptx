"""Контракты шлюза mcp (замечания преподавателя, п. 2, 3, 7, 8).

backend и worker → mcp: все операции с моделями, инструменты, ретривер Qdrant, промпты,
датасеты и метрики Langfuse — инструменты MCP (Streamable HTTP, путь /mcp) и OpenAI-совместимый
вход /v1/chat/completions для Deep Agent, RAGAS и DeepEval.

mcp → backend: перед операцией mcp спрашивает у backend, можно ли её выполнить
(POST /internal/authz/check). Ответ кэшируется в mcp на ttl_s.

Кто есть кто — в JWT (pptxgen_contracts.service_auth):
- backend/worker → mcp: aud=mcp, sub=owner_id, scope «tools» (и «eval» у CLI оценки),
  ctx = {run_id, job_id, step};
- mcp → backend: aud=backend, sub=mcp, scope «authz»;
- mcp → llm: aud=llm, sub=owner_id, scope «llm», ctx = RunInfo (с бюджетом из ответа backend).
"""

import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pptxgen_contracts.llm_api import SearchHit, Usage

# Права (scope) в токенах сервисов.
SCOPE_TOOLS = "tools"  # backend/worker → mcp: инструменты задачи
SCOPE_EVAL = "eval"  # CLI оценки: роль judge, датасеты, оценки, автоисправление промптов
SCOPE_AUTHZ = "authz"  # mcp → backend: запрос прав
SCOPE_LLM = "llm"  # mcp → llm

# Действия, о которых mcp спрашивает backend. Роль чата — после двоеточия.
ACTION_CHAT = "llm.chat:{role}"
ACTION_TOKENS = "llm.tokens"
ACTION_EMBED = "llm.embed"
ACTION_INDEX = "rag.index"
ACTION_RETRIEVE = "rag.retrieve"
ACTION_USAGE = "llm.usage"
ACTION_PROMPT_READ = "prompt.read"
ACTION_EVAL = "eval.write"
TOOL_ACTIONS = {
    "scan_file": "tool.scan_file",
    "parse_document": "tool.parse_document",
    "render_preview": "tool.render_preview",
    "find_image": "tool.find_image",
}

# Разделы хранилища, ключи которых инструмент может получить на вход.
KEY_SECTIONS = {
    "scan_file": ("uploads",),
    "parse_document": ("uploads",),
    "render_preview": ("versions",),
}


class AuthzRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    action: str = Field(min_length=1, max_length=80, pattern=r"^[a-z_.:-]+$")
    run_id: str | None = Field(default=None, max_length=64)
    job_id: str | None = Field(default=None, max_length=64)
    keys: list[str] = Field(default_factory=list, max_length=50)
    eval: bool = False  # у вызывающего было право eval (CLI оценки)


class AuthzDecision(BaseModel):
    allow: bool
    reason: str = ""
    budget_usd: Decimal = Decimal(0)
    ttl_s: int = Field(default=30, ge=0, le=600)


class PromptOut(BaseModel):
    """Промпт из Langfuse (метка production или указанная) или признак «нет такого»."""

    found: bool
    name: str
    text: str = ""
    version: int | None = None
    label: str = ""
    config: dict[str, Any] = Field(default_factory=dict)


class EmbedResult(BaseModel):
    vectors: list[list[float]]
    model: str
    usage: Usage = Field(default_factory=Usage)


class IndexResult(BaseModel):
    indexed: int
    deleted: int = 0
    usage: Usage = Field(default_factory=Usage)


class RetrieveResult(BaseModel):
    results: list[SearchHit]
    strategy: str
    cached: bool = False
    usage: Usage = Field(default_factory=Usage)


Strategy = Literal["hybrid_colbert", "hybrid", "dense", "sparse"]


class PromptFixProposal(BaseModel):
    """Итог `propose_prompt_fix`: новая версия промпта с меткой candidate."""

    name: str
    version: int | None
    label: str
    text: str
    rationale: str
    source: Literal["langfuse", "local"]


class PromotionDecision(BaseModel):
    """Итог `promote_prompt`: перевели ли кандидата в production и почему."""

    promoted: bool
    name: str
    version: int | None
    reason: str
    baseline: dict[str, float]
    candidate: dict[str, float]


_TOOL_ERROR = re.compile(r"^(?:Error executing tool [\w-]+: )?([a-z_]+): (.*)$", re.DOTALL)


def parse_tool_error(text: str) -> tuple[str, str]:
    """Код и причина из ошибки инструмента mcp («<код>: <причина>»; SDK добавляет префикс
    «Error executing tool <имя>: »). Нераспознанный текст — tool_error."""
    match = _TOOL_ERROR.match(text.strip())
    if match is None:
        return "tool_error", text.strip()[:500]
    return match.group(1), match.group(2)[:500]
