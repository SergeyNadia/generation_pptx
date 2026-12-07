"""McpModelClient — реализация порта ModelClient через шлюз mcp (замечания преподавателя, п. 2–4).

backend и worker ходят только в mcp: модели, инструменты, ретривер Qdrant, промпты и оценки
Langfuse — инструменты MCP (Streamable HTTP). Каждый вызов несёт свежий JWT (Ed25519):
iss — backend или worker, aud — mcp, sub — owner_id из JWT пользователя, ctx — run_id, job_id
и шаг. Бюджет запуска backend не передаёт: mcp сам спросит его у backend вместе с правами.

Ядро backend синхронное (задачи идут в потоках воркера), клиент MCP — асинхронный: каждый
вызов — короткий цикл событий. Сервер mcp работает без состояния сессии, поэтому реплики mcp
за mcp-lb взаимозаменяемы.
"""

import asyncio
import concurrent.futures
import json
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.gateway_api import (
    SCOPE_EVAL,
    SCOPE_TOOLS,
    EmbedResult,
    IndexResult,
    PromotionDecision,
    PromptFixProposal,
    PromptOut,
    RetrieveResult,
    parse_tool_error,
)
from pptxgen_contracts.llm_api import (
    ChatResponse,
    DatasetItemIn,
    IndexChunk,
    ScoreItem,
    SearchHit,
    TokensResponse,
    UsageSummary,
)

from app.core.ports import BudgetExceededError, ModelServiceError, RunContext

INDEX_BATCH = 500  # чанков в одном вызове index_chunks
MAX_REPLACE = 2000  # переиндексация документа — одним вызовом (удаление старых точек после)
EMBED_BATCH = 256
STATUS = {"forbidden": 403, "budget_exceeded": 402, "tool_error": 502}

HttpFactory = Callable[[dict[str, str]], httpx2.AsyncClient]


def run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Корутина из синхронного кода; внутри работающего цикла — в отдельном потоке."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class McpModelClient:
    def __init__(
        self,
        url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 300.0,
        *,
        eval_scope: bool = False,
        http_factory: HttpFactory | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.signer = signer
        self.timeout_s = timeout_s
        self.eval_scope = eval_scope
        self.http_factory = http_factory

    def close(self) -> None:
        return None

    def with_eval_scope(self) -> "McpModelClient":
        """Клиент CLI оценки: в токене есть право eval (судья, датасеты, автоисправление)."""
        return McpModelClient(
            self.url,
            self.signer,
            self.timeout_s,
            eval_scope=True,
            http_factory=self.http_factory,
        )

    # ---------------------------------------------------------------- транспорт

    def token(self, ctx: RunContext) -> dict[str, str]:
        scope = [SCOPE_TOOLS, SCOPE_EVAL] if self.eval_scope else [SCOPE_TOOLS]
        context = {"run_id": str(ctx.run_id), "job_id": str(ctx.job_id), "step": ctx.step[:120]}
        return self.signer.header("mcp", ctx.owner_id, scope=scope, context=context)

    def _http(self, headers: dict[str, str]) -> httpx2.AsyncClient:
        if self.http_factory is not None:
            return self.http_factory(headers)
        return httpx2.AsyncClient(headers=headers, timeout=self.timeout_s)

    async def _call(
        self, headers: dict[str, str], name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        http = self._http(headers)
        try:
            async with (
                http,
                Client(
                    streamable_http_client(f"{self.url}/mcp", http_client=http),
                    read_timeout_seconds=self.timeout_s,
                ) as client,
            ):
                result = await client.call_tool(name, arguments)
        except (httpx2.HTTPError, OSError) as error:
            raise ModelServiceError("mcp_unavailable", type(error).__name__) from error
        except Exception as error:  # протокол MCP, 401 и т. п.
            raise ModelServiceError(
                "mcp_error", f"{type(error).__name__}: {error}"[:300]
            ) from error
        return _payload(result)

    def call(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return run_sync(self._call(self.token(ctx), name, arguments))

    # ---------------------------------------------------------------- порт ModelClient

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
        arguments: dict[str, Any] = {
            "role": role,
            "messages": messages,
            "response_schema_name": schema_name,
        }
        optional = {
            "response_schema": response_schema,
            "tools": tools,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "prompt": prompt,
        }
        arguments.update({k: v for k, v in optional.items() if v is not None})
        return ChatResponse.model_validate(self.call(ctx, "chat", arguments))

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.call(ctx, name, arguments)

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]:
        data = self.call(ctx, "count_tokens", {"role": role, "texts": texts})
        return TokensResponse.model_validate(data).counts

    def get_prompt(self, ctx: RunContext, name: str) -> PromptOut | None:
        prompt = PromptOut.model_validate(self.call(ctx, "get_prompt", {"name": name}))
        return prompt if prompt.found else None

    def embed(self, ctx: RunContext, texts: list[str], mode: str = "document") -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            data = self.call(ctx, "embed", {"texts": batch, "mode": mode})
            vectors.extend(EmbedResult.model_validate(data).vectors)
        return vectors

    def index_chunks(
        self, ctx: RunContext, chunks: list[IndexChunk], *, replace_documents: bool = False
    ) -> int:
        """Пачками по INDEX_BATCH. При replace_documents старые точки документов удаляются
        после записи последней пачки: keep_ids должен видеть все новые чанки сразу."""
        if replace_documents and len(chunks) > MAX_REPLACE:
            raise ValueError(f"переиндексация за раз — не больше {MAX_REPLACE} чанков")
        indexed = 0
        batch_size = MAX_REPLACE if replace_documents else INDEX_BATCH
        for start in range(0, len(chunks), batch_size):
            batch = [c.model_dump() for c in chunks[start : start + batch_size]]
            arguments = {"chunks": batch, "replace_documents": replace_documents}
            indexed += IndexResult.model_validate(self.call(ctx, "index_chunks", arguments)).indexed
        return indexed

    def search_chunks(
        self,
        ctx: RunContext,
        query: str,
        job_id: str,
        *,
        top_k: int = 20,
        strategy: str = "hybrid_colbert",
    ) -> list[SearchHit]:
        arguments = {"query": query, "job_id": job_id, "top_k": top_k, "strategy": strategy}
        return RetrieveResult.model_validate(self.call(ctx, "retrieve", arguments)).results

    def scores(self, ctx: RunContext, items: list[ScoreItem]) -> int:
        data = self.call(ctx, "push_scores", {"scores": [i.model_dump() for i in items]})
        return int(data.get("count", 0))

    def push_dataset(self, name: str, items: list[DatasetItemIn]) -> int:
        payload = {"name": name, "items": [i.model_dump() for i in items]}
        return int(self.call(_eval_ctx(), "push_dataset", payload).get("count", 0))

    def usage(self, ctx: RunContext) -> UsageSummary:
        return UsageSummary.model_validate(self.call(ctx, "run_usage", {}))

    def finish_run(self, ctx: RunContext) -> UsageSummary:
        return UsageSummary.model_validate(self.call(ctx, "finish_run", {}))

    # ---------------------------------------------------------------- оценка и автоисправление

    def llm_health(self) -> dict[str, Any]:
        """Статусы ролей llm (через mcp): CLI оценки проверяет судью перед прогоном."""
        return self.call(_eval_ctx(), "llm_health", {})

    def publish_prompt(self, name: str, text: str, invariants: list[str]) -> dict[str, Any]:
        arguments = {"name": name, "text": text, "invariants": invariants}
        return self.call(_eval_ctx(), "publish_prompt", arguments)

    def get_prompt_label(self, ctx: RunContext, name: str, label: str) -> PromptOut:
        return PromptOut.model_validate(
            self.call(ctx, "get_prompt", {"name": name, "label": label})
        )

    def propose_prompt_fix(
        self,
        ctx: RunContext,
        name: str,
        current_text: str,
        failures: list[dict[str, Any]],
        invariants: list[str],
        notes: str = "",
    ) -> PromptFixProposal:
        arguments = {
            "name": name,
            "current_text": current_text,
            "failures": failures,
            "invariants": invariants,
            "notes": notes,
        }
        return PromptFixProposal.model_validate(self.call(ctx, "propose_prompt_fix", arguments))

    def promote_prompt(
        self,
        ctx: RunContext,
        name: str,
        version: int | None,
        baseline: dict[str, float],
        candidate: dict[str, float],
        attacks_passed: bool,
        baseline_version: int | None = None,
    ) -> PromotionDecision:
        arguments = {
            "name": name,
            "version": version,
            "baseline": baseline,
            "candidate": candidate,
            "attacks_passed": attacks_passed,
            "baseline_version": baseline_version,
        }
        return PromotionDecision.model_validate(self.call(ctx, "promote_prompt", arguments))


def _eval_ctx() -> RunContext:
    import uuid

    run = uuid.uuid4()
    return RunContext("eval", run, run, Decimal(0), step="eval:dataset")


def _payload(result: Any) -> dict[str, Any]:
    """Структурированный результат инструмента или ошибка с кодом (forbidden, budget_exceeded…).

    В MCP SDK 2.x поля CallToolResult называются is_error и structured_content.
    """
    texts = [getattr(block, "text", "") for block in getattr(result, "content", [])]
    if getattr(result, "is_error", False):
        code, message = parse_tool_error(" ".join(t for t in texts if t))
        if code == "budget_exceeded":
            raise BudgetExceededError(message)
        raise ModelServiceError(code, message, STATUS.get(code, 502))
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        inner = structured.get("result")
        return inner if isinstance(inner, dict) and len(structured) == 1 else structured
    for text in texts:
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                return {"text": text}
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    return {}
