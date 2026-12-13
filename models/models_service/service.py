"""Ядро сервиса models (карта уровня 1, блок 9): роль → пул деплойментов, векторы, токены.

llm → POST /v1/chat (роль, схема; run_id, owner_id и остаток бюджета — в JWT от llm) → остаток
исчерпан? budget_exceeded, к провайдеру не идём (вторая линия: бюджет считает llm) → пул
деплойментов роли (балансировка и переключение при 429/5xx) → ответ с usage и cost_usd.
models не хранит состояния: расход запуска записывает llm в базу llm.

Векторы: /v1/encode считает dense (роль embeddings, с кэшем), sparse BM25 и ColBERT. Куда
писать векторы и где искать, models не знает: Qdrant — только у Retriever в mcp.
"""

import asyncio
import hashlib
import logging
import struct
import time
from decimal import Decimal
from typing import Any

import httpx
from pptxgen_contracts.cache import AsyncCache, MemoryCache
from pptxgen_contracts.engine_api import RunInfo
from pptxgen_contracts.models_api import (
    CHAT_ROLES,
    EncodeResponse,
    SparseVector,
    TokensResponse,
    Usage,
    VectorKind,
)
from pptxgen_contracts.vectors import encode_matrix

from models_service.provider import Provider, ProviderError, ProviderResult
from models_service.roles import RoleConfig
from models_service.routing import DeploymentPool
from models_service.settings import Settings
from models_service.tokens import METHOD, estimate_tokens
from models_service.vectors import (
    Bm25Encoder,
    ColbertEncoder,
    Encoders,
    FakeColbert,
    FakeDense,
    Mode,
)

log = logging.getLogger("pptxgen.models")


class ServiceError(Exception):
    code = "models_error"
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


class EmbeddingsError(ServiceError):
    code = "embeddings_failed"
    http_status = 503


class ColbertUnavailableError(ServiceError):
    code = "colbert_unavailable"
    http_status = 503


STATUS_BY_ERROR = {"provider_timeout": "timeout", "rate_limited": "rate_limited"}


class ModelsService:
    def __init__(
        self,
        settings: Settings,
        roles: dict[str, RoleConfig],
        provider: Provider,
        *,
        encoders: Encoders | None = None,
        pools: dict[str, list[RoleConfig]] | None = None,
        cache: AsyncCache | None = None,
    ) -> None:
        self.settings = settings
        self.roles = roles
        self.provider = provider
        self.encoders = encoders or default_encoders(settings)
        self.cache: AsyncCache = cache or MemoryCache("models:")
        deployments = pools or {name: [role] for name, role in roles.items()}
        self.pools = {
            name: DeploymentPool(
                items,
                cooldown_s=settings.deployment_cooldown_s,
                max_cooldown_s=settings.deployment_max_cooldown_s,
            )
            for name, items in deployments.items()
        }

    def role(self, name: str) -> RoleConfig:
        if name not in CHAT_ROLES:
            raise UnknownRoleError(f"неизвестная роль для чата: {name!r}")
        role = self.roles[name]
        if self.settings.llm_provider_mode == "real" and not role.configured:
            raise RoleNotConfiguredError(f"роль {name} не настроена: задайте {_env(name)}_MODEL")
        return role

    @staticmethod
    def _check_budget(run: RunInfo) -> None:
        """Остаток бюджета запуска считает llm и кладёт в JWT; ноль — к провайдеру не идём."""
        if run.budget_usd <= 0:
            raise BudgetExceededError("бюджет запуска исчерпан")

    async def chat(
        self,
        role_name: str,
        body: dict[str, Any],
        run: RunInfo,
        prompt: dict[str, Any] | None = None,
    ) -> ProviderResult:
        role = self.role(role_name)
        self._check_budget(run)

        payload = dict(body)
        payload.setdefault("temperature", role.temperature)
        payload.setdefault("max_tokens", role.max_tokens)
        used: dict[str, RoleConfig] = {}

        async def attempt(deployment: RoleConfig) -> ProviderResult:
            used["role"] = deployment
            started = time.monotonic()
            try:
                result = await self.provider.chat(deployment, payload)
            except ProviderError as error:
                latency = int((time.monotonic() - started) * 1000)
                status = STATUS_BY_ERROR.get(error.code, "error")
                log.warning(
                    "роль %s, деплоймент %s: %s за %d мс (run %s)",
                    role_name,
                    deployment.deployment,
                    status,
                    latency,
                    run.run_id,
                )
                raise
            result.raw.setdefault("_latency_ms", int((time.monotonic() - started) * 1000))
            return result

        result = await self.pools[role_name].call(attempt)
        deployment = used["role"]
        cost = result.cost_usd if result.cost_usd is not None else Decimal(0)
        result.cost_usd = cost
        result.raw["_deployment"] = deployment.deployment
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

    # ---------------------------------------------------------------- векторы

    async def encode(
        self, texts: list[str], mode: Mode, kinds: list[VectorKind], run: RunInfo
    ) -> EncodeResponse:
        """Векторы для llm. dense — через кэш (Redis), sparse и ColBERT — локально."""
        response = EncodeResponse()
        if "dense" in kinds:
            vectors, usage, model, cached = await self.embed(texts, mode, run)
            response.dense, response.usage, response.model = vectors, usage, model
            response.cached = cached
        if "sparse" in kinds:
            bm25 = self.encoders.bm25
            encode = bm25.document if mode == "document" else bm25.query
            response.sparse = [SparseVector.model_validate(encode(t)) for t in texts]
        if "colbert" in kinds:
            colbert = self._colbert()
            if mode == "document":
                matrices = await asyncio.to_thread(colbert.documents, texts)
            else:
                matrices = [await asyncio.to_thread(colbert.query, t) for t in texts]
            response.colbert = [encode_matrix(m) for m in matrices]
        return response

    async def embed(
        self, texts: list[str], mode: Mode, run: RunInfo
    ) -> tuple[list[list[float]], Usage, str, int]:
        """dense-векторы; повторный текст той же модели берётся из кэша (п. 5), без провайдера."""
        dense = self.encoders.dense
        model = dense.model if dense is not None else ""
        keys = [_embed_key(model, mode, t) for t in texts]
        found: dict[int, list[float]] = {}
        for index, key in enumerate(keys):
            raw = await self.cache.get(key)
            if raw is not None:
                found[index] = _unpack_vector(raw)
        missing = [i for i in range(len(texts)) if i not in found]
        total = Usage()
        for start in range(0, len(missing), self.settings.embed_batch):
            batch = missing[start : start + self.settings.embed_batch]
            part, usage, model = await self._dense([texts[i] for i in batch], mode, run)
            total = _add(total, usage)
            for index, vector in zip(batch, part, strict=True):
                found[index] = vector
                await self.cache.set(
                    keys[index], _pack_vector(vector), self.settings.embed_cache_ttl_s
                )
        return [found[i] for i in range(len(texts))], total, model, len(texts) - len(missing)

    def _colbert(self) -> ColbertEncoder:
        if self.encoders.colbert is None:
            raise ColbertUnavailableError(
                "модель ColBERT не загружена (COLBERT_MODEL, кэш моделей), см. /health"
            )
        return self.encoders.colbert

    async def _dense(
        self, texts: list[str], mode: Mode, run: RunInfo
    ) -> tuple[list[list[float]], Usage, str]:
        dense = self.encoders.dense
        if dense is None:
            raise RoleNotConfiguredError(
                "роль embeddings не настроена: задайте EMBEDDINGS_MODEL (или см. /health)"
            )
        self._check_budget(run)
        try:
            vectors, tokens, cost_value = await dense.embed(texts, mode)
        except Exception as exc:
            raise EmbeddingsError(f"эмбеддинги не получены: {_describe(exc)}") from exc
        cost = Decimal(str(cost_value))
        return vectors, Usage(tokens_in=tokens, tokens_out=0, cost_usd=cost), dense.model


def _env(role: str) -> str:
    return role.upper().replace("-", "_")


def default_encoders(settings: Settings) -> Encoders:
    """fake-режим — детерминированные кодировщики; в real их собирает main при старте."""
    if settings.llm_provider_mode == "fake":
        return Encoders(
            Bm25Encoder(), FakeDense(settings.dense_dim), FakeColbert(settings.colbert_dim)
        )
    return Encoders(Bm25Encoder(), None, None)


def _embed_key(model: str, mode: str, text: str) -> str:
    digest = hashlib.sha256(f"{model}\x00{mode}\x00{text}".encode()).hexdigest()
    return f"emb:{digest}"


def _pack_vector(vector: list[float]) -> bytes:
    """float32 little-endian: в кэше та же точность, что в Qdrant."""
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack_vector(raw: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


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
