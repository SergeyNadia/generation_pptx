"""Контекст для слайда в сценарии 3 (схема 3.2c, «Поиск и упаковка в 3–4k токенов»).

Запрос слайда → векторы запроса от models (dense, sparse BM25, ColBERT) → Retriever mcp
`search_chunks` (один запрос к Qdrant: dense и sparse → RRF → ColBERT; фильтр owner_id и job_id
из JWT) → чанки с текстом и score → дубли отбрасываются → токены токенайзером slide-writer →
по убыванию score до бюджета → каждый чанк в теге `<chunk>` с коротким id, источником,
разделом и страницей.

Текст чанка — данные: `<`, `>` и `&` экранируются, поэтому документ не может закрыть тег
и выдать свой текст за инструкцию. Короткие id (c1, c2, …) потом проверяются в `sources`
слайда: модель может сослаться только на выданные чанки.
"""

import hashlib
import uuid
from dataclasses import dataclass
from html import escape

from pptxgen_contracts.gateway_api import SearchHit
from pptxgen_contracts.models_api import VectorKind

from llm_engine.core.injection import strip_injections
from llm_engine.ports import RunContext, Services

TAG_OVERHEAD_TOKENS = 30  # тег, атрибуты и перевод строки на один чанк
KINDS: dict[str, list[VectorKind]] = {
    "hybrid_colbert": ["dense", "sparse", "colbert"],
    "hybrid": ["dense", "sparse"],
    "dense": ["dense"],
    "sparse": ["sparse"],
}


@dataclass(frozen=True)
class ContextChunk:
    ref: str  # короткий id для модели: c1, c2, …
    chunk_id: uuid.UUID
    text: str
    source: str
    section: str
    pages: tuple[int, ...]
    score: float
    tokens: int


@dataclass(frozen=True)
class SlideContext:
    chunks: list[ContextChunk]
    tokens: int

    @property
    def refs(self) -> dict[str, uuid.UUID]:
        return {c.ref: c.chunk_id for c in self.chunks}

    def render(self) -> str:
        lines = ["<chunks>"]
        for chunk in self.chunks:
            attrs = {
                "id": chunk.ref,
                "source": chunk.source,
                "section": chunk.section,
                "page": ",".join(str(p) for p in chunk.pages),
            }
            rendered = " ".join(f'{k}="{escape(v, quote=True)}"' for k, v in attrs.items() if v)
            lines.append(
                f"  <chunk {rendered}>{escape(strip_injections(chunk.text), quote=False)}</chunk>"
            )
        lines.append("</chunks>")
        return "\n".join(lines)


class ContextBuilder:
    def __init__(
        self,
        services: Services,
        budget_tokens: int = 3500,
        top_k: int = 20,
        strategy: str = "hybrid_colbert",
    ) -> None:
        self.services = services
        self.budget_tokens = budget_tokens
        self.top_k = top_k
        self.strategy = strategy

    def search(self, ctx: RunContext, job_id: uuid.UUID, query: str) -> list[SearchHit]:
        kinds = KINDS.get(self.strategy)
        if kinds is None:
            raise ValueError(f"неизвестная стратегия {self.strategy!r}")
        vectors = self.services.encode(ctx.at("search"), [query[:4000]], "query", kinds)
        query_vectors = {
            "dense": vectors.dense[0] if vectors.dense else None,
            "sparse": vectors.sparse[0].model_dump() if vectors.sparse else None,
            "colbert": vectors.colbert[0] if vectors.colbert else None,
        }
        found = self.services.call_tool(
            ctx.at("search"),
            "search_chunks",
            {
                "job_id": str(job_id),
                "vectors": {k: v for k, v in query_vectors.items() if v is not None},
                "top_k": self.top_k,
                "strategy": self.strategy,
            },
        )
        return [SearchHit.model_validate(item) for item in found.get("results", [])]

    def build(self, ctx: RunContext, job_id: uuid.UUID, query: str) -> SlideContext:
        unique: list[tuple[uuid.UUID, SearchHit]] = []
        seen_ids: set[uuid.UUID] = set()
        seen_texts: set[str] = set()
        for hit in sorted(self.search(ctx, job_id, query), key=lambda h: -h.score):
            try:
                chunk_id = uuid.UUID(hit.chunk_id)
            except ValueError:
                continue
            digest = hashlib.sha256(" ".join(hit.text.split()).lower().encode()).hexdigest()
            if not hit.text.strip() or chunk_id in seen_ids or digest in seen_texts:
                continue
            seen_ids.add(chunk_id)
            seen_texts.add(digest)
            unique.append((chunk_id, hit))
        counts = (
            self.services.count_tokens(
                ctx.at("tokens"), "slide-writer", [hit.text for _, hit in unique]
            )
            if unique
            else []
        )
        chunks: list[ContextChunk] = []
        total = 0
        for (chunk_id, hit), tokens in zip(unique, counts, strict=True):
            cost = tokens + TAG_OVERHEAD_TOKENS
            if total + cost > self.budget_tokens:
                continue  # следующий, более короткий чанк ещё может поместиться
            total += cost
            chunks.append(
                ContextChunk(
                    ref=f"c{len(chunks) + 1}",
                    chunk_id=chunk_id,
                    text=hit.text,
                    source=hit.source,
                    section=" / ".join(hit.headings),
                    pages=tuple(hit.pages),
                    score=hit.score,
                    tokens=tokens,
                )
            )
        return SlideContext(chunks, total)
