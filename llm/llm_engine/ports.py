"""Порты Core Engine (карта уровня 1, блок 5): чем ядро llm пользуется снаружи.

- Services — модели (сервис models) и инструменты (mcp) за одним фасадом. Реализация
  (gateway.Gateway) перед каждым вызовом модели проверяет бюджет запуска по базе llm, после —
  пишет расход; вызовы mcp идут с JWT llm, доступ к каждой операции mcp спрашивает у backend.
- PromptSource — промпты из Langfuse (langfuse_hub).
Ядро не знает ни адресов сервисов, ни ключей, ни провайдеров моделей.
"""

import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Protocol

from pptxgen_contracts.engine_api import UsageOut
from pptxgen_contracts.models_api import ChatResponse, EncodeResponse, VectorKind


@dataclass(frozen=True)
class RunContext:
    """Контекст запуска: из JWT backend; уходит в JWT llm → mcp и llm → models."""

    owner_id: str
    run_id: uuid.UUID
    job_id: uuid.UUID
    budget_usd: Decimal
    step: str = ""

    def at(self, step: str) -> "RunContext":
        return replace(self, step=step)


class BudgetExceededError(Exception):
    """Бюджет запуска исчерпан: задача завершается с ошибкой budget_exceeded (раздел 4.7)."""

    code = "budget_exceeded"


class ServiceError(Exception):
    """models или mcp недоступны либо вернули ошибку (код — для причины в задаче)."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status


ModelServiceError = ServiceError  # прежнее имя в ядре


class Services(Protocol):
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

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]: ...

    def encode(
        self, ctx: RunContext, texts: list[str], mode: str, kinds: list[VectorKind]
    ) -> EncodeResponse: ...

    def call_tool(
        self, ctx: RunContext, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]: ...

    def usage(self, ctx: RunContext) -> UsageOut: ...

    def finish(self, ctx: RunContext) -> UsageOut:
        """Итог расхода запуска; трейс в Langfuse закрывается."""
        ...


class PromptSource(Protocol):
    def get_prompt(self, name: str, label: str) -> Any: ...
