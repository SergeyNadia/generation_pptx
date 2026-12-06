"""Ядро llm-сервиса: вызов роли с проверкой бюджета, учётом расхода и трейсом (раздел 4.2).

backend → POST /v1/chat (роль, схема, run_id, бюджет) → сумма расхода по run_id в базе llm →
лимит исчерпан? budget_exceeded, к провайдеру не идём → иначе провайдер → запись расхода →
ответ с usage и cost_usd.

Векторы (этап 5): /v1/index и /v1/search считают три вектора (dense — роль embeddings,
sparse BM25 и ColBERT — локально) и вызывают инструменты mcp index_chunks и search_chunks.
owner_id в mcp всегда берётся из RunInfo backend.
"""

import asyncio
import json
import time
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
from pptxgen_contracts.llm_api import (
    CHAT_ROLES,
    IndexChunk,
    RunInfo,
    SearchHit,
    SearchRequest,
    TokensResponse,
    Usage,
    UsageSummary,
)
from pptxgen_contracts.vectors import encode_matrix

from llm_service.provider import Provider, ProviderError, ProviderResult
from llm_service.roles import RoleConfig
from llm_service.settings import Settings
from llm_service.tokens import METHOD, estimate_tokens
from llm_service.tools import PUBLIC_TOOLS, ToolCaller, ToolError
from llm_service.tracing import TraceEvent, Tracer
from llm_service.usage import MemoryUsageStore, UsageEntry, UsageStore
from llm_service.vectors import (
    Bm25Encoder,
    ColbertEncoder,
    Encoders,
    FakeColbert,
    FakeDense,
    Mode,
)


class ServiceError(Exception):
    code = "llm_error"
    http_status = 500


class BudgetExceededError(ServiceError):
    code = "budget_exceeded"
    http_status = 402


class RoleNotConfiguredError(ServiceError):
    code = "role_not_configured"
    http_status = 503


class UnknownRoleError(ServiceError):
    code = "unknown_role"
    http_status = 400


class UnknownToolError(ServiceError):
    code = "unknown_tool"
    http_status = 404


class ForbiddenKeyError(ServiceError):
    code = "forbidden_key"
    http_status = 403


class EmbeddingsError(ServiceError):
    code = "embeddings_failed"
    http_status = 503


class ColbertUnavailableError(ServiceError):
    code = "colbert_unavailable"
    http_status = 503


OWNER_SCOPED_TOOLS = frozenset({"find_image", "index_chunks", "search_chunks"})
STATUS_BY_ERROR = {"provider_timeout": "timeout", "rate_limited": "rate_limited"}


class LlmService:
    def __init__(
        self,
        settings: Settings,
        roles: dict[str, RoleConfig],
        provider: Provider,
        usage: UsageStore | MemoryUsageStore,
        tracer: Tracer,
        tools: ToolCaller,
        *,
        encoders: Encoders | None = None,
    ) -> None:
        self.settings = settings
        self.roles = roles
        self.provider = provider
        self.usage = usage
        self.tracer = tracer
        self.tools = tools
        self.encoders = encoders or default_encoders(settings)

    def role(self, name: str) -> RoleConfig:
        if name not in CHAT_ROLES:
            raise UnknownRoleError(f"неизвестная роль для чата: {name!r}")
        role = self.roles[name]
        if self.settings.llm_provider_mode == "real" and not role.configured:
            raise RoleNotConfiguredError(f"роль {name} не настроена: задайте {_env(name)}_MODEL")
        return role

    async def chat(self, role_name: str, body: dict[str, Any], run: RunInfo) -> ProviderResult:
        role = self.role(role_name)
        budget = min(run.budget_usd, self.settings.max_budget_usd)
        spent = await asyncio.to_thread(self.usage.spent, run.run_id, run.owner_id)
        if spent >= budget:
            await self._log(run, role, "", 0, 0, Decimal(0), "budget_exceeded", 0, None)
            self._trace(run, role, "", body, None, 0, 0, Decimal(0), "budget_exceeded")
            raise BudgetExceededError(
                f"бюджет запуска {budget} USD исчерпан (израсходовано {spent})"
            )

        payload = dict(body)
        payload.setdefault("temperature", role.temperature)
        payload.setdefault("max_tokens", role.max_tokens)
        started = time.monotonic()
        try:
            result = await self.provider.chat(role, payload)
        except ProviderError as error:
            latency = int((time.monotonic() - started) * 1000)
            status = STATUS_BY_ERROR.get(error.code, "error")
            await self._log(run, role, role.model, 0, 0, Decimal(0), status, latency, str(error))
            self._trace(run, role, role.model, body, None, 0, 0, Decimal(0), str(error))
            raise
        latency = int((time.monotonic() - started) * 1000)
        cost = result.cost_usd if result.cost_usd is not None else Decimal(0)
        result.cost_usd = cost
        await self._log(
            run, role, result.model, result.tokens_in, result.tokens_out, cost, "ok", latency, None
        )
        output = {"content": result.content, "tool_calls": result.tool_calls}
        self._trace(
            run, role, result.model, body, output, result.tokens_in, result.tokens_out, cost
        )
        return result

    async def tool(self, name: str, arguments: dict[str, Any], run: RunInfo) -> dict[str, Any]:
        if name not in PUBLIC_TOOLS:
            raise UnknownToolError(f"инструмент {name!r} недоступен")
        key = arguments.get("key")
        if isinstance(key, str) and _key_owner(key) != run.owner_id:
            # инструменты по ключу файла: только свои файлы (владелец — второй сегмент ключа)
            raise ForbiddenKeyError("ключ файла принадлежит другому владельцу")
        if name in OWNER_SCOPED_TOOLS:
            # owner_id берётся из RunInfo backend (JWT), а не из аргументов модели.
            arguments = {**arguments, "owner_id": run.owner_id}
        error: str | None = None
        result: dict[str, Any] = {}
        try:
            result = await self.tools.call(name, arguments)
        except ToolError as exc:
            error = str(exc)
            raise
        finally:
            self.tracer.record(
                TraceEvent(
                    run.run_id,
                    run.owner_id,
                    run.step,
                    f"tool:{name}",
                    "tool",
                    "",
                    arguments,
                    result,
                    error=error,
                )
            )
        return result

    def tokens(self, role_name: str, texts: list[str]) -> TokensResponse:
        if role_name not in self.roles:
            raise UnknownRoleError(f"неизвестная роль: {role_name!r}")
        dense = self.encoders.dense
        counter = getattr(dense, "count_tokens", None)
        if role_name == "embeddings" and dense is not None and callable(counter):
            # локальная модель эмбеддингов: точный счёт её токенайзером (раздел 5.2)
            return TokensResponse(
                counts=list(counter(texts)), estimated=False, method=f"tokenizer:{dense.model}"
            )
        return TokensResponse(
            counts=[estimate_tokens(t) for t in texts], estimated=True, method=METHOD
        )

    async def summary(self, run_id: str, owner_id: str) -> UsageSummary:
        return await asyncio.to_thread(self.usage.summary, run_id, owner_id)

    async def finish(self, run_id: str, owner_id: str) -> UsageSummary:
        await asyncio.to_thread(self.tracer.flush)
        return await self.summary(run_id, owner_id)

    # ---------------------------------------------------------------- векторы и поиск

    async def embed(
        self, texts: list[str], mode: Mode, run: RunInfo
    ) -> tuple[list[list[float]], Usage, str]:
        vectors: list[list[float]] = []
        total = Usage()
        model = ""
        for start in range(0, len(texts), self.settings.embed_batch):
            batch = texts[start : start + self.settings.embed_batch]
            part, usage, model = await self._dense(batch, mode, run, "embed")
            vectors.extend(part)
            total = _add(total, usage)
        return vectors, total, model

    async def index(
        self, chunks: list[IndexChunk], run: RunInfo, replace_documents: bool = False
    ) -> tuple[int, int, Usage]:
        colbert = self._colbert()
        total = Usage()
        points: list[dict[str, Any]] = []
        for start in range(0, len(chunks), self.settings.embed_batch):
            group = chunks[start : start + self.settings.embed_batch]
            texts = [c.text for c in group]
            dense, usage, _ = await self._dense(texts, "document", run, "index")
            total = _add(total, usage)
            matrices = await asyncio.to_thread(colbert.documents, texts)
            for item, vector, matrix in zip(group, dense, matrices, strict=True):
                points.append(
                    {
                        "chunk_id": item.chunk_id,
                        "job_id": item.job_id,
                        "document_id": item.document_id,
                        "ordinal": item.ordinal,
                        "tokens": item.tokens,
                        "dense": vector,
                        "sparse": self.encoders.bm25.document(item.text),
                        "colbert": encode_matrix(matrix),
                    }
                )
        upserted = 0
        for batch in _payload_batches(points, self.settings.mcp_max_payload_bytes):
            arguments = {"owner_id": run.owner_id, "points": batch}
            result = await self._traced_tool("index_chunks", arguments, run, len(batch))
            upserted += int(result.get("upserted", 0))
        deleted = 0
        if replace_documents:
            # сначала запись новых точек, потом удаление старых: поиск не видит «дыры»
            keep = [c.chunk_id for c in chunks]
            by_job: dict[str, set[str]] = {}
            for c in chunks:
                by_job.setdefault(c.job_id, set()).add(c.document_id)
            for job_id, documents in sorted(by_job.items()):
                arguments = {
                    "owner_id": run.owner_id,
                    "job_id": job_id,
                    "document_ids": sorted(documents),
                    "keep_ids": keep,
                }
                result = await self._traced_tool("delete_chunks", arguments, run, len(keep))
                deleted += int(result.get("deleted", 0))
        return upserted, deleted, total

    async def search(self, request: SearchRequest, run: RunInfo) -> tuple[list[SearchHit], Usage]:
        arguments: dict[str, Any] = {
            "owner_id": run.owner_id,  # из контекста запуска, а не из запроса
            "job_id": request.job_id,
            "strategy": request.strategy,
            "top_k": request.top_k,
            "prefetch_k": request.prefetch_k,
        }
        usage = Usage()
        if request.strategy in ("hybrid_colbert", "hybrid", "dense"):
            [vector], usage, _ = await self._dense([request.query], "query", run, "search")
            arguments["dense"] = vector
        if request.strategy in ("hybrid_colbert", "hybrid", "sparse"):
            arguments["sparse"] = self.encoders.bm25.query(request.query)
        if request.strategy == "hybrid_colbert":
            matrix = await asyncio.to_thread(self._colbert().query, request.query)
            arguments["colbert"] = encode_matrix(matrix)
        result: dict[str, Any] = {}
        error: str | None = None
        try:
            result = await self.tools.call("search_chunks", arguments)
        except ToolError as exc:
            error = str(exc)
            raise
        finally:
            self.tracer.record(
                TraceEvent(
                    run.run_id,
                    run.owner_id,
                    run.step,
                    f"search:{request.strategy}",
                    "retriever",
                    "",
                    {"query": request.query, "job_id": request.job_id, "top_k": request.top_k},
                    result.get("results"),
                    error=error,
                )
            )
        hits = [SearchHit.model_validate(item) for item in result.get("results", [])]
        return hits, usage

    def _colbert(self) -> ColbertEncoder:
        if self.encoders.colbert is None:
            raise ColbertUnavailableError(
                "модель ColBERT не загружена (COLBERT_MODEL, кэш моделей), см. /health"
            )
        return self.encoders.colbert

    async def _dense(
        self, texts: list[str], mode: Mode, run: RunInfo, endpoint: str
    ) -> tuple[list[list[float]], Usage, str]:
        role = self.roles["embeddings"]
        dense = self.encoders.dense
        if dense is None:
            raise RoleNotConfiguredError(
                "роль embeddings не настроена: задайте EMBEDDINGS_MODEL (или см. /health)"
            )
        budget = min(run.budget_usd, self.settings.max_budget_usd)
        spent = await asyncio.to_thread(self.usage.spent, run.run_id, run.owner_id)
        if spent >= budget:
            await self._log(
                run, role, dense.model, 0, 0, Decimal(0), "budget_exceeded", 0, None, endpoint
            )
            raise BudgetExceededError(
                f"бюджет запуска {budget} USD исчерпан (израсходовано {spent})"
            )
        started = time.monotonic()
        try:
            vectors, tokens, cost_value = await dense.embed(texts, mode)
        except Exception as exc:
            latency = int((time.monotonic() - started) * 1000)
            reason = _describe(exc)
            await self._log(
                run, role, dense.model, 0, 0, Decimal(0), "error", latency, reason, endpoint
            )
            self._trace_embedding(run, dense.model, endpoint, len(texts), 0, Decimal(0), reason)
            raise EmbeddingsError(f"эмбеддинги не получены: {reason}") from exc
        latency = int((time.monotonic() - started) * 1000)
        cost = Decimal(str(cost_value))
        await self._log(run, role, dense.model, tokens, 0, cost, "ok", latency, None, endpoint)
        self._trace_embedding(run, dense.model, endpoint, len(texts), tokens, cost, None)
        return vectors, Usage(tokens_in=tokens, tokens_out=0, cost_usd=cost), dense.model

    async def _traced_tool(
        self, name: str, arguments: dict[str, Any], run: RunInfo, points: int
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        error: str | None = None
        try:
            result = await self.tools.call(name, arguments)
        except ToolError as exc:
            error = str(exc)
            raise
        finally:
            # векторы в трейс не пишем: только объём пачки и ответ инструмента
            self.tracer.record(
                TraceEvent(
                    run.run_id,
                    run.owner_id,
                    run.step,
                    f"tool:{name}",
                    "tool",
                    "",
                    {"points": points},
                    result,
                    error=error,
                )
            )
        return result

    def _trace_embedding(
        self,
        run: RunInfo,
        model: str,
        endpoint: str,
        count: int,
        tokens: int,
        cost: Decimal,
        error: str | None,
    ) -> None:
        self.tracer.record(
            TraceEvent(
                run_id=run.run_id,
                owner_id=run.owner_id,
                step=run.step,
                name=f"embeddings:{endpoint}",
                kind="embedding",
                model=model,
                input={"texts": count},  # тексты документов в трейс не уходят
                output=None,
                tokens_in=tokens,
                tokens_out=0,
                cost_usd=cost,
                error=error,
            )
        )

    async def _log(
        self,
        run: RunInfo,
        role: RoleConfig,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost: Decimal,
        status: str,
        latency_ms: int,
        error: str | None,
        endpoint: str = "chat",
    ) -> None:
        entry = UsageEntry(
            run.run_id,
            run.owner_id,
            role.name,
            model or role.model,
            endpoint,
            tokens_in,
            tokens_out,
            cost,
            status,
            latency_ms,
            error,
        )
        await asyncio.to_thread(self.usage.record, entry)

    def _trace(
        self,
        run: RunInfo,
        role: RoleConfig,
        model: str,
        body: dict[str, Any],
        output: Any,
        tokens_in: int,
        tokens_out: int,
        cost: Decimal,
        error: str | None = None,
    ) -> None:
        self.tracer.record(
            TraceEvent(
                run_id=run.run_id,
                owner_id=run.owner_id,
                step=run.step,
                name=f"{role.name}:{run.step or 'chat'}",
                kind="generation",
                model=model,
                input=body.get("messages"),
                output=output,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=cost,
                error=error,
            )
        )


def _env(role: str) -> str:
    return role.upper().replace("-", "_")


def default_encoders(settings: Settings) -> Encoders:
    """fake-режим — детерминированные кодировщики; в real их собирает main при старте."""
    if settings.llm_provider_mode == "fake":
        return Encoders(
            Bm25Encoder(), FakeDense(settings.dense_dim), FakeColbert(settings.colbert_dim)
        )
    return Encoders(Bm25Encoder(), None, None)


def _add(a: Usage, b: Usage) -> Usage:
    return Usage(
        tokens_in=a.tokens_in + b.tokens_in,
        tokens_out=a.tokens_out + b.tokens_out,
        cost_usd=a.cost_usd + b.cost_usd,
    )


def _describe(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, ValueError):
        return str(error)[:200]
    return type(error).__name__


def _payload_batches(points: list[dict[str, Any]], limit: int) -> Iterator[list[dict[str, Any]]]:
    """Пачки точек для index_chunks: JSON пачки не больше limit байт (одна точка — всегда).

    1 КБ оставлен на конверт вызова (owner_id, JSON-RPC MCP).
    """
    budget = max(limit - 1024, 1)
    batch: list[dict[str, Any]] = []
    size = 0
    for point in points:
        point_size = len(json.dumps(point).encode()) + 2
        if batch and size + point_size > budget:
            yield batch
            batch, size = [], 0
        batch.append(point)
        size += point_size
    if batch:
        yield batch


def _key_owner(key: str) -> str:
    parts = key.split("/")
    return parts[1] if len(parts) > 2 else ""
