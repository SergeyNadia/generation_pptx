"""Контекст для слайда в сценарии 3 (разделы 4.4 и 5.2, «Упаковка в 3–4k токенов»).

ретривер mcp `retrieve` (chunk_id и score) → тексты из Postgres (только свои чанки этой
задачи) → токены токенайзером slide-writer → по убыванию score до бюджета, дубли
отбрасываются → каждый чанк в теге `<chunk>` с коротким id, источником, разделом и страницей.

Текст чанка — данные: `<`, `>` и `&` экранируются, поэтому документ не может закрыть тег
и выдать свой текст за инструкцию. Короткие id (c1, c2, …) потом проверяются в `sources`
слайда: модель может сослаться только на выданные чанки.
"""

import uuid
from dataclasses import dataclass
from html import escape

from app.core.ports import ModelClient, Repository, RunContext

TAG_OVERHEAD_TOKENS = 30  # тег, атрибуты и перевод строки на один чанк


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
            lines.append(f"  <chunk {rendered}>{escape(chunk.text, quote=False)}</chunk>")
        lines.append("</chunks>")
        return "\n".join(lines)


class ContextBuilder:
    def __init__(
        self,
        repo: Repository,
        models: ModelClient,
        budget_tokens: int = 3500,
        top_k: int = 20,
        strategy: str = "hybrid_colbert",
    ) -> None:
        self.repo = repo
        self.models = models
        self.budget_tokens = budget_tokens
        self.top_k = top_k
        self.strategy = strategy

    def build(self, ctx: RunContext, job_id: uuid.UUID, query: str) -> SlideContext:
        hits = self.models.search_chunks(
            ctx.at("search"), query, str(job_id), top_k=self.top_k, strategy=self.strategy
        )
        scores: dict[uuid.UUID, float] = {}
        for hit in hits:
            try:
                scores.setdefault(uuid.UUID(hit.chunk_id), hit.score)
            except ValueError:
                continue
        records = self.repo.get_chunks(ctx.owner_id, job_id, list(scores))
        sources = {d.id: d.filename for d in self.repo.list_documents(ctx.owner_id, job_id)}
        records.sort(key=lambda r: -scores[r.id])
        unique, seen = [], set()
        for record in records:  # точки без строки в Postgres (устаревшие) сюда не попадают
            if record.text_hash in seen:
                continue
            seen.add(record.text_hash)
            unique.append(record)
        counts = (
            self.models.count_tokens(ctx.at("tokens"), "slide-writer", [r.text for r in unique])
            if unique
            else []
        )
        chunks: list[ContextChunk] = []
        total = 0
        for record, tokens in zip(unique, counts, strict=True):
            cost = tokens + TAG_OVERHEAD_TOKENS
            if total + cost > self.budget_tokens:
                continue  # следующий, более короткий чанк ещё может поместиться
            total += cost
            chunks.append(
                ContextChunk(
                    ref=f"c{len(chunks) + 1}",
                    chunk_id=record.id,
                    text=record.text,
                    source=sources.get(record.document_id, ""),
                    section=" / ".join(record.heading_path),
                    pages=tuple(record.pages),
                    score=scores[record.id],
                    tokens=tokens,
                )
            )
        return SlideContext(chunks, total)
