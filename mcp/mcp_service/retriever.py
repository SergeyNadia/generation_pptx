"""Retriever в mcp (карта уровня 1, блок 4; схемы 3.2a и 3.2c).

Индексация: llm присылает чанки с текстом, метаданными и тремя векторами от models → точки
Qdrant (owner_id из JWT, job_id, document_id, текст в payload); при переиндексации старые
точки документов удаляются после записи новых (поиск не видит «дыры»).

Поиск: llm присылает векторы запроса (dense, sparse, ColBERT) → один запрос Query API:
dense top-50 и sparse top-50 → RRF → ColBERT MaxSim → top-k. Фильтр по owner_id и job_id
ставит сам Retriever. Ответ — чанки с текстом и score.

Кэш поиска: ключ — владелец, задача, «поколение» индекса задачи, стратегия, top_k и хэш
векторов запроса. Индексация увеличивает поколение — старые ответы кэша больше не находятся.
"""

import hashlib
import json
from typing import Any

from pptxgen_contracts.cache import AsyncCache, MemoryCache
from pptxgen_contracts.gateway_api import (
    IndexPoint,
    IndexResult,
    QueryVectors,
    SearchHit,
    SearchResult,
)
from qdrant_client import AsyncQdrantClient

from mcp_service.qdrant_store import CollectionSpec
from mcp_service.qdrant_tools import MAX_POINTS, delete_chunks, index_chunks, search_chunks

KINDS_BY_STRATEGY = {
    "hybrid_colbert": ("dense", "sparse", "colbert"),
    "hybrid": ("dense", "sparse"),
    "dense": ("dense",),
    "sparse": ("sparse",),
}


class Retriever:
    def __init__(
        self,
        qdrant: AsyncQdrantClient,
        spec: CollectionSpec,
        cache: AsyncCache | None = None,
        *,
        cache_ttl_s: int = 600,
    ) -> None:
        self.qdrant = qdrant
        self.spec = spec
        self.cache: AsyncCache = cache or MemoryCache("mcp:")
        self.cache_ttl_s = cache_ttl_s

    async def index(
        self,
        owner_id: str,
        points: list[IndexPoint],
        replace_documents: bool = False,
        keep_ids: list[str] | None = None,
    ) -> IndexResult:
        """replace_documents: после записи удалить точки этих документов, кроме keep_ids
        (по умолчанию — точки этого вызова). Большой документ llm пишет пачками, а keep_ids со
        всеми чанками документа передаёт в последней."""
        upserted = 0
        for start in range(0, len(points), MAX_POINTS):
            group = [p.model_dump(mode="json") for p in points[start : start + MAX_POINTS]]
            result = await index_chunks(self.qdrant, self.spec, owner_id, group)
            upserted += int(result.get("upserted", 0))
        jobs: dict[str, set[str]] = {}
        for point in points:
            jobs.setdefault(point.job_id, set()).add(point.document_id)
        deleted = 0
        if replace_documents:
            keep = list(keep_ids) if keep_ids is not None else [p.chunk_id for p in points]
            for job_id, documents in sorted(jobs.items()):
                result = await delete_chunks(
                    self.qdrant, self.spec, owner_id, job_id, sorted(documents), keep
                )
                deleted += int(result.get("deleted", 0))
        for job_id in jobs:  # новые точки — новое поколение: кэш поиска задачи устарел
            await self.cache.incr(_generation_key(owner_id, job_id))
        return IndexResult(indexed=upserted, deleted=deleted)

    async def search(
        self,
        owner_id: str,
        job_id: str,
        vectors: QueryVectors,
        *,
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> SearchResult:
        kinds = KINDS_BY_STRATEGY.get(strategy)
        if kinds is None:
            raise ValueError(f"неизвестная стратегия {strategy!r}")
        arguments: dict[str, Any] = {
            kind: value for kind in kinds if (value := getattr(vectors, kind)) is not None
        }
        if "sparse" in arguments:
            arguments["sparse"] = vectors.sparse.model_dump() if vectors.sparse else None
        generation = await self._generation(owner_id, job_id)
        digest = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()
        key = f"ret:{owner_id}:{job_id}:{generation}:{strategy}:{top_k}:{prefetch_k}:{digest}"
        cached = await self.cache.get(key)
        if cached is not None:
            hits = [SearchHit.model_validate(h) for h in json.loads(cached)]
            return SearchResult(results=hits, strategy=strategy, cached=True)
        found = await search_chunks(
            self.qdrant,
            self.spec,
            owner_id,  # фильтр владельца — из JWT, а не из аргументов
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
        return SearchResult(results=hits, strategy=strategy)

    async def _generation(self, owner_id: str, job_id: str) -> str:
        raw = await self.cache.get(_generation_key(owner_id, job_id))
        return raw.decode() if raw is not None else "0"


def _generation_key(owner_id: str, job_id: str) -> str:
    return f"gen:{owner_id}:{job_id}"
