"""Конвейер документов сценария 3 в llm (схема 3.2a): parse → Quality Gate → чанки → индекс.

Для каждого документа задачи:
1. mcp `parse_document`: Docling (+OCR), DoclingDocument и элементы — в `parsed/<owner>/…`,
   элементы приходят в ответе (у llm нет доступа к SeaweedFS);
2. Quality Gate: плохой документ получает статус rejected с причиной, остальные идут дальше;
3. чанкование (схема 3.2b), дедупликация по хэшу текста в пределах задачи;
4. три вектора на чанк (dense, sparse BM25, ColBERT) — сервис models;
5. Retriever mcp `index_chunks`: точки в Qdrant, текст и метаданные в payload; устаревшие
   точки документа удаляются; статус indexed.

Итог по каждому документу уходит в backend событием (backend пишет статус в базу app).
Повторный запуск идемпотентен: id чанка детерминирован (документ, номер, хэш текста).
Ошибка инструмента на одном документе отсеивает только его; недоступность mcp или models,
бюджет и т. п. прерывают конвейер.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from pptxgen_contracts.engine_api import DocumentUpdate, JobDocument
from pptxgen_contracts.gateway_api import IndexPoint
from pptxgen_contracts.models_api import SparseVector
from pptxgen_contracts.parsed import ParsedElements
from pydantic import ValidationError

from llm_engine.core import quality
from llm_engine.core.chunking import ChunkDraft, Chunker, ChunkingConfig
from llm_engine.ports import RunContext, ServiceError, Services

MAX_CHUNKS_PER_DOCUMENT = 2000
INDEX_BATCH = 32  # чанков в одном вызове models /v1/encode и mcp index_chunks


@dataclass(frozen=True)
class DocumentOutcome:
    document_id: uuid.UUID
    filename: str
    status: str  # indexed | rejected
    reason: str | None = None
    message: str | None = None
    chunks: int = 0


@dataclass(frozen=True)
class IngestReport:
    outcomes: list[DocumentOutcome] = field(default_factory=list)

    @property
    def indexed(self) -> list[DocumentOutcome]:
        return [o for o in self.outcomes if o.status == "indexed"]

    @property
    def rejected(self) -> list[DocumentOutcome]:
        return [o for o in self.outcomes if o.status == "rejected"]

    @property
    def chunks(self) -> int:
        return sum(o.chunks for o in self.outcomes)


Emit = Callable[[DocumentUpdate], None]


class DocumentPipeline:
    def __init__(
        self,
        services: Services,
        chunking: ChunkingConfig | None = None,
        quality_config: quality.QualityConfig | None = None,
    ) -> None:
        self.services = services
        self.chunking = chunking or ChunkingConfig()
        self.quality = quality_config or quality.QualityConfig()

    def run(
        self,
        ctx: RunContext,
        documents: list[JobDocument],
        emit: Emit | None = None,
    ) -> IngestReport:
        accepted: list[frozenset[int]] = []
        seen_hashes: set[str] = set()
        outcomes = []
        for document in documents:
            outcome, update = self._process(ctx, document, accepted, seen_hashes)
            outcomes.append(outcome)
            if emit is not None:
                emit(update)
        return IngestReport(outcomes)

    # ---------------------------------------------------------------- один документ

    def _process(
        self,
        ctx: RunContext,
        document: JobDocument,
        accepted: list[frozenset[int]],
        seen_hashes: set[str],
    ) -> tuple[DocumentOutcome, DocumentUpdate]:
        try:
            answer = self.services.call_tool(
                ctx.at("parse"),
                "parse_document",
                {"key": document.upload_key, "document_id": str(document.id)},
            )
        except ServiceError as error:
            if error.code != "tool_error":
                raise  # mcp недоступен или отказал в доступе — это ошибка задачи
            answer = {"status": "failed", "reason": "parse_failed"}
        elements = self._elements(document, answer)
        verdict = quality.check(answer, elements, accepted, self.quality)
        if not verdict.accepted or elements is None:
            return self._reject(document, verdict.reason or "parse_failed", verdict)
        drafts = self._chunker(ctx).chunk(elements.elements)
        drafts = [d for d in drafts if d.text_hash not in seen_hashes]
        if not drafts:
            return self._reject(document, "empty", verdict)
        if len(drafts) > MAX_CHUNKS_PER_DOCUMENT:
            return self._reject(document, "too_many_pages", verdict)
        accepted.append(verdict.fingerprint)
        seen_hashes.update(d.text_hash for d in drafts)
        ids = [uuid.uuid5(document.id, f"{n}:{d.text_hash}") for n, d in enumerate(drafts)]
        self._index(ctx, document, drafts, ids, verdict.language)
        update = DocumentUpdate(
            id=document.id,
            status="indexed",
            language=verdict.language,
            parsed_key=str(answer.get("parsed_key") or "") or None,
        )
        outcome = DocumentOutcome(document.id, document.filename, "indexed", chunks=len(drafts))
        return outcome, update

    def _index(
        self,
        ctx: RunContext,
        document: JobDocument,
        drafts: list[ChunkDraft],
        ids: list[uuid.UUID],
        language: str | None,
    ) -> None:
        keep = [str(i) for i in ids]
        for start in range(0, len(drafts), INDEX_BATCH):
            group = list(zip(ids[start : start + INDEX_BATCH], drafts[start : start + INDEX_BATCH],
                             strict=True))  # fmt: skip
            vectors = self.services.encode(
                ctx.at("index"),
                [d.embed_text for _, d in group],
                "document",
                ["dense", "sparse", "colbert"],
            )
            dense, sparse, colbert = (
                vectors.dense or [],
                vectors.sparse or [],
                vectors.colbert or [],
            )
            points = [
                IndexPoint(
                    chunk_id=str(chunk_id),
                    job_id=str(ctx.job_id),
                    document_id=str(document.id),
                    ordinal=start + offset,
                    tokens=draft.tokens,
                    text=draft.text,
                    source=document.filename,
                    headings=list(draft.headings)[-8:],
                    pages=list(draft.pages)[:64],
                    element_type=draft.element_type,
                    language=draft.language if draft.language != "unknown" else language,
                    dense=dense[offset],
                    sparse=SparseVector.model_validate(sparse[offset]),
                    colbert=colbert[offset],
                ).model_dump(mode="json")
                for offset, (chunk_id, draft) in enumerate(group)
            ]
            last = start + INDEX_BATCH >= len(drafts)
            arguments: dict[str, object] = {"points": points, "replace_documents": last}
            if last:
                arguments["keep_ids"] = keep
            self.services.call_tool(ctx.at("index"), "index_chunks", arguments)

    @staticmethod
    def _elements(document: JobDocument, answer: dict[str, object]) -> ParsedElements | None:
        if answer.get("status") != "ok":
            return None
        try:
            elements = ParsedElements.model_validate(answer.get("elements"))
        except ValidationError:
            return None
        return elements if elements.document_id == str(document.id) else None

    @staticmethod
    def _reject(
        document: JobDocument, reason: str, verdict: quality.Verdict
    ) -> tuple[DocumentOutcome, DocumentUpdate]:
        message = quality.REASONS.get(reason, reason)
        update = DocumentUpdate(
            id=document.id, status="rejected", reject_reason=reason, language=verdict.language
        )
        outcome = DocumentOutcome(document.id, document.filename, "rejected", reason, message)
        return outcome, update

    def _chunker(self, ctx: RunContext) -> Chunker:
        def count(texts: list[str]) -> list[int]:
            return self.services.count_tokens(ctx.at("tokens"), "embeddings", texts)

        def embed(texts: list[str]) -> list[list[float]]:
            vectors = self.services.encode(ctx.at("chunk"), texts, "document", ["dense"])
            return vectors.dense or []

        return Chunker(self.chunking, count, embed)
