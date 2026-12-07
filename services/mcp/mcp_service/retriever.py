"""Ретривер Qdrant внутри mcp (замечание преподавателя, п. 8).

Индексация: тексты чанков → llm /v1/encode (dense, sparse BM25, ColBERT) → точки Qdrant
с payload (owner_id из JWT, job_id, document_id); при переиндексации — удаление старых точек
документов после записи новых (поиск не видит «дыры»).

Поиск: запрос → векторы запроса нужных видов → Qdrant (dense top-50 и sparse top-50 → RRF →
ColBERT MaxSim → top-k), фильтр по owner_id и job_id ставит сам ретривер.

Кэш поиска (п. 5): ключ — владелец, задача, «поколение» индекса задачи, стратегия, top_k и хэш
запроса. Индексация увеличивает поколение — старые ответы кэша больше не находятся.
"""

import hashlib
import json
from typing import Any

from pptxgen_contracts.cache import AsyncCache, MemoryCache
from pptxgen_contracts.gateway_api import IndexResult, RetrieveResult
from pptxgen_contracts.llm_api import IndexChunk, RunInfo, SearchHit, Usage
from qdrant_client import AsyncQdrantClient

from mcp_service.llm_client import LlmClient
from mcp_service.qdrant_store import CollectionSpec
from mcp_service.qdrant_tools import delete_chunks, index_chunks, search_chunks

KINDS_BY_STRATEGY = {
    "hybrid_colbert": ["dense", "sparse", "colbert"],
    "hybrid": ["dense", "sparse"],
    "dense": ["dense"],
    "sparse": ["sparse"],
}


class Retriever:
    def __init__(
        self,
        llm: LlmClient,
        qdrant: AsyncQdrantClient,
        spec: CollectionSpec,
        cache: AsyncCache | None = None,
        *,
        batch: int = 32,
        cache_ttl_s: int = 600,
    ) -> None:
        self.llm = llm
        self.qdrant = qdrant
        self.spec = spec
        self.cache: AsyncCache = cache or MemoryCache("mcp:")
        self.batch = batch
        self.cache_ttl_s = cache_ttl_s

    async def index(
        self, run: RunInfo, chunks: list[IndexChunk], replace_documents: bool = False
    ) -> IndexResult:
        usage = Usage()
        upserted = 0
        for start in range(0, len(chunks), self.batch):
            group = chunks[start : start + self.batch]
            vectors = await self.llm.encode(
                run, [c.text for c in group], "document", ["dense", "sparse", "colbert"]
            )
            usage = _add(usage, vectors.usage)
            dense, sparse, colbert = vectors.dense or [], vectors.sparse or [], vectors.colbert
            points = [
                {
                    "chunk_id": item.chunk_id,
                    "job_id": item.job_id,
                    "document_id": item.document_id,
                    "ordinal": item.ordinal,
                    "tokens": item.tokens,
                    "dense": dense[i],
                    "sparse": sparse[i].model_dump(),
                    "colbert": (colbert or [])[i],
                }
                for i, item in enumerate(group)
            ]
            result = await index_chunks(self.qdrant, self.spec, run.owner_id, points)
            upserted += int(result.get("upserted", 0))
        deleted = 0
        jobs: dict[str, set[str]] = {}
        for c in chunks:
            jobs.setdefault(c.job_id, set()).add(c.document_id)
        if replace_documents:
            keep = [c.chunk_id for c in chunks]
            for job_id, documents in sorted(jobs.items()):
                result = await delete_chunks(
                    self.qdrant, self.spec, run.owner_id, job_id, sorted(documents), keep
                )
                deleted += int(result.get("deleted", 0))
        for job_id in jobs:  # новые точки — новое поколение: кэш поиска задачи устарел
            await self.cache.incr(_generation_key(run.owner_id, job_id))
        return IndexResult(indexed=upserted, deleted=deleted, usage=usage)

    async def retrieve(
        self,
        run: RunInfo,
        query: str,
        job_id: str,
        *,
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> RetrieveResult:
        kinds = KINDS_BY_STRATEGY.get(strategy)
        if kinds is None:
            raise ValueError(f"неизвестная стратегия {strategy!r}")
        generation = await self._generation(run.owner_id, job_id)
        digest = hashlib.sha256(query.encode()).hexdigest()
        key = f"ret:{run.owner_id}:{job_id}:{generation}:{strategy}:{top_k}:{prefetch_k}:{digest}"
        cached = await self.cache.get(key)
        if cached is not None:
            hits = [SearchHit.model_validate(h) for h in json.loads(cached)]
            return RetrieveResult(results=hits, strategy=strategy, cached=True)
        vectors = await self.llm.encode(run, [query], "query", kinds)
        arguments: dict[str, Any] = {}
        if vectors.dense:
            arguments["dense"] = vectors.dense[0]
        if vectors.sparse:
            arguments["sparse"] = vectors.sparse[0].model_dump()
        if vectors.colbert:
            arguments["colbert"] = vectors.colbert[0]
        found = await search_chunks(
            self.qdrant,
            self.spec,
            run.owner_id,  # фильтр владельца — из JWT, а не из аргументов
            job_id,
            top_k=top_k,
            prefetch_k=prefetch_k,
            strategy=strategy,
            **arguments,
        )
        hits = [SearchHit.model_validate(item) for item in found.get("results", [])]
        await self.cache.set(
            key, json.dumps([h.model_dump() for h in hits]).encode(), self.cache_ttl_s
        )
        return RetrieveResult(results=hits, strategy=strategy, usage=vectors.usage)

    async def _generation(self, owner_id: str, job_id: str) -> str:
        raw = await self.cache.get(_generation_key(owner_id, job_id))
        return raw.decode() if raw is not None else "0"


def _generation_key(owner_id: str, job_id: str) -> str:
    return f"gen:{owner_id}:{job_id}"


def _add(a: Usage, b: Usage) -> Usage:
    return Usage(
        tokens_in=a.tokens_in + b.tokens_in,
        tokens_out=a.tokens_out + b.tokens_out,
        cost_usd=a.cost_usd + b.cost_usd,
    )
