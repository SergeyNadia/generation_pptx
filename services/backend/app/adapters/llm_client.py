"""HttpModelClient — реализация порта ModelClient: HTTP к llm-сервису (раздел 3.4).

backend не знает ни провайдера, ни модели, ни ключей: только роль, run_id, owner_id и бюджет.
"""

from decimal import Decimal
from typing import Any

import httpx
from pptxgen_contracts.llm_api import (
    HEADER_OWNER_ID,
    ChatResponse,
    CountResponse,
    DatasetItemIn,
    EmbedResponse,
    ErrorBody,
    IndexChunk,
    IndexResponse,
    ScoreItem,
    SearchHit,
    SearchResponse,
    TokensResponse,
    ToolResponse,
    UsageSummary,
)

from app.core.ports import BudgetExceededError, ModelServiceError, RunContext

INDEX_BATCH = 500  # чанков в одном /v1/index
MAX_REPLACE = 2000  # лимит контракта IndexRequest: переиндексация документа — одним запросом
EMBED_BATCH = 256


class HttpModelClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_s: float = 120.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout_s)
        self.auth = {"Authorization": f"Bearer {token}"}

    def close(self) -> None:
        self.client.close()

    @staticmethod
    def _run(ctx: RunContext) -> dict[str, Any]:
        return {
            "run_id": str(ctx.run_id),
            "owner_id": ctx.owner_id,
            "budget_usd": str(ctx.budget_usd),
            "step": ctx.step,
        }

    def _request(
        self, method: str, path: str, *, json: Any = None, headers: dict[str, str] | None = None
    ) -> Any:
        try:
            response = self.client.request(
                method, path, json=json, headers={**self.auth, **(headers or {})}
            )
        except httpx.HTTPError as error:
            raise ModelServiceError("llm_unavailable", type(error).__name__) from error
        if response.status_code >= 400:
            self._raise(response)
        return response.json()

    @staticmethod
    def _raise(response: httpx.Response) -> None:
        try:
            error = ErrorBody.model_validate(response.json())
        except ValueError:
            error = ErrorBody(code="llm_error", message=response.text[:200])
        if error.code == "budget_exceeded":
            raise BudgetExceededError(error.message)
        raise ModelServiceError(error.code, error.message, response.status_code)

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
    ) -> ChatResponse:
        body: dict[str, Any] = {
            "role": role,
            "messages": messages,
            "response_schema_name": schema_name,
            "run": self._run(ctx),
        }
        optional = {
            "response_schema": response_schema,
            "tools": tools,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        body.update({key: value for key, value in optional.items() if value is not None})
        return ChatResponse.model_validate(self._request("POST", "/v1/chat", json=body))

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        body = {"arguments": arguments, "run": self._run(ctx)}
        data = self._request("POST", f"/v1/tools/{name}", json=body)
        return ToolResponse.model_validate(data).result

    def count_tokens(self, role: str, texts: list[str]) -> list[int]:
        data = self._request("POST", "/v1/tokens", json={"role": role, "texts": texts})
        return TokensResponse.model_validate(data).counts

    def embed(self, ctx: RunContext, texts: list[str], mode: str = "document") -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            body = {
                "texts": texts[start : start + EMBED_BATCH],
                "mode": mode,
                "run": self._run(ctx),
            }
            vectors.extend(
                EmbedResponse.model_validate(self._request("POST", "/v1/embed", json=body)).vectors
            )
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
            body = {"chunks": batch, "replace_documents": replace_documents, "run": self._run(ctx)}
            data = self._request("POST", "/v1/index", json=body)
            indexed += IndexResponse.model_validate(data).indexed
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
        body = {
            "query": query,
            "job_id": job_id,
            "top_k": top_k,
            "strategy": strategy,
            "run": self._run(ctx),
        }
        return SearchResponse.model_validate(self._request("POST", "/v1/search", json=body)).results

    def scores(self, ctx: RunContext, items: list[ScoreItem]) -> int:
        body = {"scores": [i.model_dump() for i in items], "run": self._run(ctx)}
        return CountResponse.model_validate(
            self._request("POST", "/v1/eval/scores", json=body)
        ).count

    def push_dataset(self, name: str, items: list[DatasetItemIn]) -> int:
        body = {"name": name, "items": [i.model_dump() for i in items]}
        data = self._request("POST", "/v1/eval/datasets", json=body)
        return CountResponse.model_validate(data).count

    def health(self) -> dict[str, Any]:
        """/health llm: статусы ролей (eval проверяет судью перед прогоном)."""
        response = self.client.get("/health", timeout=10)
        return dict(response.json())

    def usage(self, ctx: RunContext) -> UsageSummary:
        data = self._request(
            "GET", f"/v1/usage?run_id={ctx.run_id}", headers={HEADER_OWNER_ID: ctx.owner_id}
        )
        return UsageSummary.model_validate(data)

    def finish_run(self, ctx: RunContext) -> UsageSummary:
        data = self._request(
            "POST", f"/v1/runs/{ctx.run_id}/finish", headers={HEADER_OWNER_ID: ctx.owner_id}
        )
        return UsageSummary.model_validate(data)


def zero_usage(run_id: str) -> UsageSummary:
    return UsageSummary(run_id=run_id, calls=0, tokens_in=0, tokens_out=0, cost_usd=Decimal(0))
