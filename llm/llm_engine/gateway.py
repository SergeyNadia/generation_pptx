"""Gateway — реализация порта Services: модели через сервис models, инструменты через mcp.

Каждый вызов модели (уровень 2): llm проверяет бюджет run_id по базе llm → вызывает models
с JWT llm (в ctx — остаток бюджета) → models выбирает реплику и модель роли, ходит к провайдеру
и возвращает ответ с usage и cost_usd → llm записывает расход в базу llm и генерацию в трейс
Langfuse. Каждый вызов mcp: JWT llm; mcp проверяет токен и спрашивает доступ у backend.
"""

import logging
import time
from decimal import Decimal
from typing import Any

from pptxgen_contracts.engine_api import UsageOut
from pptxgen_contracts.models_api import (
    ChatResponse,
    EncodeResponse,
    SparseVector,
    Usage,
    VectorKind,
)

from llm_engine.clients.mcp import McpClient
from llm_engine.clients.models import ModelsClient
from llm_engine.ports import BudgetExceededError, RunContext, ServiceError
from llm_engine.tracing import NoopTracer, TraceEvent, Tracer
from llm_engine.usage import MemoryUsageStore, UsageEntry, UsageStore

log = logging.getLogger("pptxgen.llm.gateway")
ENCODE_BATCH = 256
TOKENS_BATCH = 1000
RETRIEVER_TOOLS = frozenset({"index_chunks", "search_chunks"})


def _summary(arguments: dict[str, Any]) -> dict[str, Any]:
    """Что писать в трейс о вызове инструмента: без текстов документов и векторов."""
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str):
            out[key] = value if len(value) <= 200 else f"<{len(value)} символов>"
        elif isinstance(value, list):
            out[key] = f"<{len(value)} шт.>"
        elif isinstance(value, int | float | bool) or value is None:
            out[key] = value
    return out


class Gateway:
    def __init__(
        self,
        models: ModelsClient,
        mcp: McpClient,
        usage: UsageStore | MemoryUsageStore,
        tracer: Tracer | None = None,
        max_budget_usd: Decimal = Decimal("5"),
    ) -> None:
        self.models = models
        self.mcp = mcp
        self.store = usage
        self.tracer: Tracer = tracer or NoopTracer()
        self.max_budget_usd = max_budget_usd

    # ---------------------------------------------------------------- бюджет и учёт

    def _left(self, ctx: RunContext) -> Decimal:
        budget = min(ctx.budget_usd, self.max_budget_usd)
        return budget - self.store.spent(str(ctx.run_id), ctx.owner_id)

    def _check(self, ctx: RunContext, role: str, endpoint: str) -> Decimal:
        left = self._left(ctx)
        if left <= 0:
            self._log(ctx, role, "", endpoint, Usage(), "budget_exceeded", 0, None)
            raise BudgetExceededError(
                f"бюджет запуска {min(ctx.budget_usd, self.max_budget_usd)} USD исчерпан"
            )
        return left

    def _log(
        self,
        ctx: RunContext,
        role: str,
        model: str,
        endpoint: str,
        usage: Usage,
        status: str,
        latency_ms: int,
        error: str | None,
    ) -> None:
        self.store.record(
            UsageEntry(
                str(ctx.run_id),
                ctx.owner_id,
                role,
                model,
                endpoint,
                usage.tokens_in,
                usage.tokens_out,
                usage.cost_usd,
                status,
                latency_ms,
                error,
            )
        )

    # ---------------------------------------------------------------- модели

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
        left = self._check(ctx, role, "chat")
        body: dict[str, Any] = {"role": role, "messages": messages}
        if response_schema is not None:
            body["response_schema"] = response_schema
            body["response_schema_name"] = schema_name
        if tools:
            body["tools"] = tools
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        started = time.monotonic()
        try:
            answer = self.models.chat(ctx, left, body)
        except (ServiceError, BudgetExceededError) as error:
            latency = int((time.monotonic() - started) * 1000)
            status = "budget_exceeded" if isinstance(error, BudgetExceededError) else "error"
            self._log(ctx, role, "", "chat", Usage(), status, latency, str(error)[:500])
            self._trace(ctx, f"{role}:{ctx.step or 'chat'}", "generation", "", messages, None,
                        Usage(), str(error)[:500], prompt)  # fmt: skip
            raise
        latency = int((time.monotonic() - started) * 1000)
        self._log(ctx, role, answer.model, "chat", answer.usage, "ok", latency, None)
        output = {
            "content": answer.content,
            "tool_calls": [c.model_dump() for c in answer.tool_calls],
        }
        metadata = {"deployment": answer.deployment}
        self._trace(ctx, f"{role}:{ctx.step or 'chat'}", "generation", answer.model, messages,
                    output, answer.usage, None, prompt, metadata)  # fmt: skip
        return answer

    def record_openai(
        self,
        ctx: RunContext,
        role: str,
        model: str,
        usage: Usage,
        payload: Any = None,
        output: Any = None,
    ) -> None:
        """Расход вызова через OpenAI-совместимый вход models (Deep Agent, RAGAS, DeepEval);
        payload и output (хвост истории и ответ агента) — в трейс, маскирует трейсер."""
        self._log(ctx, role, model, "chat_completions", usage, "ok", 0, None)
        self._trace(ctx, f"{role}:{ctx.step or 'agent'}", "generation", model, payload, output,
                    usage, None)  # fmt: skip

    def budget_left(self, ctx: RunContext) -> Decimal:
        return self._left(ctx)

    def check_budget(self, ctx: RunContext, role: str) -> Decimal:
        return self._check(ctx, role, "chat_completions")

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]:
        counts: list[int] = []
        for start in range(0, len(texts), TOKENS_BATCH):
            counts += self.models.tokens(ctx, role, texts[start : start + TOKENS_BATCH]).counts
        return counts

    def encode(
        self, ctx: RunContext, texts: list[str], mode: str, kinds: list[VectorKind]
    ) -> EncodeResponse:
        """Векторы через models: dense стоит денег (бюджет и учёт), sparse и ColBERT — локальные."""
        total = EncodeResponse(dense=[] if "dense" in kinds else None,
                               sparse=[] if "sparse" in kinds else None,
                               colbert=[] if "colbert" in kinds else None)  # fmt: skip
        for start in range(0, len(texts), ENCODE_BATCH):
            batch = texts[start : start + ENCODE_BATCH]
            left = self._check(ctx, "embeddings", "embed") if "dense" in kinds else Decimal(1)
            started = time.monotonic()
            try:
                part = self.models.encode(ctx, left, batch, mode, kinds)
            except ServiceError as error:
                latency = int((time.monotonic() - started) * 1000)
                self._log(ctx, "embeddings", "", "embed", Usage(), "error", latency,
                          str(error)[:500])  # fmt: skip
                raise
            latency = int((time.monotonic() - started) * 1000)
            if "dense" in kinds:
                self._log(ctx, "embeddings", part.model, "embed", part.usage, "ok", latency, None)
                self._trace(ctx, f"embeddings:{ctx.step or mode}", "embedding", part.model,
                            {"texts": len(batch)}, None, part.usage, None)  # fmt: skip
            _merge(total, part)
        return total

    # ---------------------------------------------------------------- инструменты mcp

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        kind = "retriever" if name in RETRIEVER_TOOLS else "tool"
        try:
            result = self.mcp.call(ctx, name, arguments)
        except (ServiceError, BudgetExceededError) as error:
            self._trace(ctx, f"{kind}:{name}", kind, "", _summary(arguments), None, Usage(),
                        str(error)[:500])  # fmt: skip
            raise
        self._trace(ctx, f"{kind}:{name}", kind, "", _summary(arguments), _summary(result),
                    Usage(), None)  # fmt: skip
        return result

    # ---------------------------------------------------------------- итог

    def usage(self, ctx: RunContext) -> UsageOut:
        return self.store.summary(str(ctx.run_id), ctx.owner_id)

    def finish(self, ctx: RunContext) -> UsageOut:
        self.tracer.flush()
        return self.usage(ctx)

    def _trace(
        self,
        ctx: RunContext,
        name: str,
        kind: str,
        model: str,
        payload: Any,
        output: Any,
        usage: Usage,
        error: str | None,
        prompt: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        meta = dict(metadata or {})
        if prompt:
            meta.update({f"prompt_{k}": v for k, v in prompt.items() if v not in (None, "")})
        self.tracer.record(
            TraceEvent(
                run_id=str(ctx.run_id),
                owner_id=ctx.owner_id,
                step=ctx.step,
                name=name,
                kind=kind,
                model=model,
                input=payload,
                output=output,
                tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out,
                cost_usd=usage.cost_usd,
                error=error,
                metadata=meta,
            )
        )


def _merge(total: EncodeResponse, part: EncodeResponse) -> None:
    if total.dense is not None:
        total.dense += part.dense or []
    if total.sparse is not None:
        total.sparse += [SparseVector.model_validate(v) for v in part.sparse or []]
    if total.colbert is not None:
        total.colbert += part.colbert or []
    total.model = part.model or total.model
    total.cached += part.cached
    total.usage = Usage(
        tokens_in=total.usage.tokens_in + part.usage.tokens_in,
        tokens_out=total.usage.tokens_out + part.usage.tokens_out,
        cost_usd=total.usage.cost_usd + part.usage.cost_usd,
    )
