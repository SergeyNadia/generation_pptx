"""Конвейер документов сценария 3 (раздел 4.3): parse → Quality Gate → чанки → индекс.

Для каждого документа задачи:
1. mcp `parse_document` (права — у backend): Docling, элементы в
   `parsed/<owner>/<doc>.elements.json`;
2. Quality Gate: плохой документ получает статус rejected с причиной, остальные идут дальше;
3. чанкование (раздел 5.2), дедупликация по хэшу текста в пределах задачи;
4. чанки в Postgres (`chunks`), статус parsed;
5. ретривер mcp `index_chunks` с replace_documents: три вектора считает llm, точки — в Qdrant,
   старые точки документа удаляются; статус indexed.

Повторный запуск идемпотентен: id чанка детерминирован (документ, номер, хэш текста),
Postgres и Qdrant приводятся к одному и тому же набору. Ошибка инструмента на одном
документе отсеивает только его; недоступность mcp или llm, бюджет и т. п. прерывают конвейер.
"""

import uuid
from dataclasses import dataclass, field

from pptxgen_contracts.llm_api import IndexChunk
from pptxgen_contracts.parsed import ParsedElements, elements_key
from pydantic import ValidationError

from app.core import quality
from app.core.chunking import Chunker, ChunkingConfig
from app.core.ports import (
    DocumentRecord,
    FileStore,
    ModelClient,
    ModelServiceError,
    NewChunk,
    Repository,
    RunContext,
)

PROCESSABLE = frozenset({"clean", "parsed", "indexed", "rejected"})
TOKEN_BATCH = 1000
MAX_CHUNKS_PER_DOCUMENT = 2000  # лимит одного index_chunks с заменой точек документа


@dataclass(frozen=True)
class DocumentOutcome:
    document_id: uuid.UUID
    filename: str
    status: str  # indexed | rejected | skipped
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


class DocumentPipeline:
    def __init__(
        self,
        repo: Repository,
        files: FileStore,
        models: ModelClient,
        chunking: ChunkingConfig | None = None,
        quality_config: quality.QualityConfig | None = None,
    ) -> None:
        self.repo = repo
        self.files = files
        self.models = models
        self.chunking = chunking or ChunkingConfig()
        self.quality = quality_config or quality.QualityConfig()

    def run(self, ctx: RunContext, job_id: uuid.UUID) -> IngestReport:
        accepted: list[frozenset[int]] = []
        seen_hashes: set[str] = set()
        outcomes = []
        for document in self.repo.list_documents(ctx.owner_id, job_id):
            if document.status not in PROCESSABLE:
                outcomes.append(DocumentOutcome(document.id, document.filename, "skipped"))
                continue
            outcomes.append(self._process(ctx, job_id, document, accepted, seen_hashes))
        return IngestReport(outcomes)

    # ---------------------------------------------------------------- один документ

    def _process(
        self,
        ctx: RunContext,
        job_id: uuid.UUID,
        document: DocumentRecord,
        accepted: list[frozenset[int]],
        seen_hashes: set[str],
    ) -> DocumentOutcome:
        owner = ctx.owner_id
        try:
            answer = self.models.call_tool(
                ctx.at("parse"),
                "parse_document",
                {"key": document.upload_key, "document_id": str(document.id)},
            )
        except ModelServiceError as error:
            if error.code != "tool_error":
                raise  # llm или mcp недоступны — это ошибка задачи, а не документа
            answer = {"status": "failed", "reason": "parse_failed"}
        elements = self._elements(owner, document, answer)
        verdict = quality.check(answer, elements, accepted, self.quality)
        if not verdict.accepted or elements is None:
            return self._reject(owner, document, verdict.reason or "parse_failed", verdict)
        drafts = self._chunker(ctx).chunk(elements.elements)
        drafts = [d for d in drafts if d.text_hash not in seen_hashes]
        if not drafts:
            return self._reject(owner, document, "empty", verdict)
        if len(drafts) > MAX_CHUNKS_PER_DOCUMENT:
            return self._reject(owner, document, "too_many_pages", verdict)
        accepted.append(verdict.fingerprint)
        seen_hashes.update(d.text_hash for d in drafts)

        chunks = [
            NewChunk(
                id=uuid.uuid5(document.id, f"{ordinal}:{draft.text_hash}"),
                ordinal=ordinal,
                text=draft.text,
                heading_path=draft.headings,
                pages=draft.pages,
                element_type=draft.element_type,
                language=draft.language if draft.language != "unknown" else verdict.language,
                token_count=draft.tokens,
                text_hash=draft.text_hash,
            )
            for ordinal, draft in enumerate(drafts)
        ]
        self.repo.replace_chunks(owner, document.id, chunks)
        self.repo.update_document(
            owner,
            document.id,
            status="parsed",
            parsed_key=answer.get("parsed_key"),
            language=verdict.language,
            reject_reason=None,
        )
        self.models.index_chunks(
            ctx.at("index"),
            [
                IndexChunk(
                    chunk_id=str(chunk.id),
                    job_id=str(job_id),
                    document_id=str(document.id),
                    ordinal=chunk.ordinal,
                    tokens=draft.embed_tokens,
                    text=draft.embed_text,
                )
                for chunk, draft in zip(chunks, drafts, strict=True)
            ],
            replace_documents=True,
        )
        self.repo.update_document(owner, document.id, status="indexed")
        return DocumentOutcome(document.id, document.filename, "indexed", chunks=len(chunks))

    def _elements(
        self, owner: str, document: DocumentRecord, answer: dict[str, object]
    ) -> ParsedElements | None:
        """Элементы читаются только по ключу, который backend строит сам: ключу из ответа
        инструмента на слово не верим (чужой документ, чужой владелец)."""
        if answer.get("status") != "ok":
            return None
        expected = elements_key(owner, str(document.id))
        if answer.get("elements_key") != expected:
            return None
        try:
            elements = ParsedElements.model_validate_json(self.files.get(expected))
        except (ValidationError, LookupError, ValueError):
            return None
        return elements if elements.document_id == str(document.id) else None

    def _reject(
        self, owner: str, document: DocumentRecord, reason: str, verdict: quality.Verdict
    ) -> DocumentOutcome:
        self.repo.replace_chunks(owner, document.id, [])
        self.repo.update_document(
            owner, document.id, status="rejected", reject_reason=reason, language=verdict.language
        )
        message = quality.REASONS.get(reason, reason)
        return DocumentOutcome(document.id, document.filename, "rejected", reason, message)

    def _chunker(self, ctx: RunContext) -> Chunker:
        def count(texts: list[str]) -> list[int]:
            result: list[int] = []
            for start in range(0, len(texts), TOKEN_BATCH):
                result.extend(
                    self.models.count_tokens(
                        ctx.at("tokens"), "embeddings", texts[start : start + TOKEN_BATCH]
                    )
                )
            return result

        def embed(texts: list[str]) -> list[list[float]]:
            return self.models.embed(ctx.at("chunk"), texts, mode="document")

        return Chunker(self.chunking, count, embed)
