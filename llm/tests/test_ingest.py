"""Конвейер документов в llm (схема 3.2a): parse → Quality Gate → чанки → векторы → индекс.

Инструменты mcp и модели — FakeServices: parse_document делит текст на абзацы, index_chunks
и search_chunks держат точки в памяти (owner, job).
"""

import uuid
from typing import Any

import pytest
from engine_kit import JOB, OWNER, ctx, tools, upload
from llm_engine.core.chunking import ChunkingConfig
from llm_engine.core.context import ContextBuilder
from llm_engine.core.ingest import INDEX_BATCH, DocumentPipeline
from llm_engine.core.quality import QualityConfig
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext, ServiceError
from pptxgen_contracts.engine_api import DocumentUpdate, JobDocument
from pptxgen_contracts.parsed import ParsedElement, ParsedElements

REPORT = (
    "Выручка компании за 2025 год выросла на двенадцать процентов "
    "благодаря продажам в регионах.\n\n"
    "Чистая прибыль снизилась на три процента из-за расходов на логистику и курсовых разниц.\n\n"
    "Склад в Казани введён в эксплуатацию, время доставки по Поволжью сократилось до двух дней."
)
OTHER = (
    "Стратегия на 2026 год: выход на рынок Казахстана, запуск онлайн-магазина "
    "и удвоение экспорта.\n\n"
    "Ключевые риски: рост ставки, дефицит кадров в IT и зависимость от импортных комплектующих."
)
GERMAN = (
    "Der Umsatz des Unternehmens stieg im Jahr 2025 um zwölf Prozent dank des Wachstums der "
    "Verkäufe in den Regionen und der Einführung neuer Produkte. Der Nettogewinn sank deutlich."
)


class Services(FakeServices):
    """Фейк с подменой ответа parse_document по ключу загрузки."""

    def __init__(self) -> None:
        super().__init__()
        self.overrides: dict[str, Any] = {}

    def _tool_parse_document(self, ctx: RunContext, key: str, document_id: str) -> dict[str, Any]:
        override = self.overrides.get(key)
        if isinstance(override, Exception):
            raise override
        if callable(override):
            return dict(override(document_id))
        if override is not None:
            return dict(override)
        return super()._tool_parse_document(ctx, key, document_id)


@pytest.fixture
def services() -> Services:
    return Services()


def pipeline(services: FakeServices) -> DocumentPipeline:
    return DocumentPipeline(
        services,
        ChunkingConfig(target_min=10, target_max=40, min_tokens=5, max_tokens=60),
        QualityConfig(min_text_chars=60),
    )


def run(services: FakeServices, documents: list[JobDocument]) -> tuple[Any, list[DocumentUpdate]]:
    updates: list[DocumentUpdate] = []
    report = pipeline(services).run(ctx(step="ingest"), documents, updates.append)
    return report, updates


def stored(services: FakeServices) -> dict[str, dict[str, Any]]:
    return services.points.get((OWNER, str(JOB)), {})


def test_documents_become_points_with_text_in_payload(services: Services) -> None:
    first, second = upload(services, "report.html", REPORT), upload(services, "plan.html", OTHER)
    report, updates = run(services, [first, second])
    assert [o.status for o in report.outcomes] == ["indexed", "indexed"]
    assert [(u.id, u.status, u.language) for u in updates] == [
        (first.id, "indexed", "ru"),
        (second.id, "indexed", "ru"),
    ]
    points = stored(services)
    assert report.chunks == len(points)
    assert {p["document_id"] for p in points.values()} == {str(first.id), str(second.id)}
    point = next(p for p in points.values() if p["document_id"] == str(first.id))
    assert point["source"] == "report.html"
    assert point["text"] in REPORT  # текст чанка хранится в payload, а не в Postgres
    assert point["language"] == "ru"
    assert {"dense", "sparse", "colbert"} <= set(point)
    assert tools(services).count("index_chunks") == 2
    index_calls = [a for _, n, a in services.calls if n == "index_chunks"]
    assert all(call["replace_documents"] for call in index_calls)
    assert set(index_calls[0]["keep_ids"]) == {
        p["chunk_id"] for p in points.values() if p["document_id"] == str(first.id)
    }


def test_rerun_is_idempotent(services: Services) -> None:
    document = upload(services, "report.html", REPORT)
    run(services, [document])
    before = set(stored(services))
    run(services, [document])
    assert set(stored(services)) == before


def test_big_document_indexed_in_batches_and_stale_removed_once(services: Services) -> None:
    text = "\n\n".join(
        f"Раздел {n}: выручка филиала номер {n} выросла на {n} процентов за отчётный год."
        for n in range(INDEX_BATCH + 8)
    )
    document = upload(services, "big.html", text)
    report, _ = run(services, [document])
    index_calls = [a for _, n, a in services.calls if n == "index_chunks"]
    assert len(index_calls) >= 2
    assert [c["replace_documents"] for c in index_calls] == [False] * (len(index_calls) - 1) + [
        True
    ]
    assert len(index_calls[-1]["keep_ids"]) == report.chunks
    assert len(stored(services)) == report.chunks


def test_bad_documents_rejected_with_reason_others_continue(services: Services) -> None:
    good = upload(services, "report.html", REPORT)
    locked, scan = upload(services, "locked.pdf", "x"), upload(services, "scan.pdf", "x")
    broken = upload(services, "broken.docx", "x")
    documents = [
        good,
        locked,
        scan,
        upload(services, "german.html", GERMAN),
        upload(services, "copy.html", REPORT + "\n\nстр. 1"),
        broken,
    ]
    services.overrides[locked.upload_key] = {"status": "rejected", "reason": "encrypted"}
    services.overrides[scan.upload_key] = scanned
    services.overrides[broken.upload_key] = ServiceError("tool_error", "Docling упал")
    report, updates = run(services, documents)
    reasons = {o.filename: o.reason for o in report.rejected}
    assert reasons == {
        "locked.pdf": "encrypted",
        "scan.pdf": "no_text",
        "german.html": "language",
        "copy.html": "duplicate",
        "broken.docx": "parse_failed",
    }
    assert [o.document_id for o in report.indexed] == [good.id]
    assert {u.reject_reason for u in updates if u.status == "rejected"} == set(reasons.values())
    assert {p["document_id"] for p in stored(services).values()} == {str(good.id)}
    assert all(o.message for o in report.rejected)


def scanned(document_id: str) -> dict[str, Any]:
    elements = ParsedElements(
        document_id=document_id, elements=[ParsedElement(type="text", text="7")]
    )
    return {"status": "ok", "kind": "pdf", "elements": elements.model_dump(mode="json")}


def test_elements_of_other_document_are_not_trusted(services: Services) -> None:
    """Ответ инструмента с элементами другого документа — документ отсеивается."""
    foreign = ParsedElements(
        document_id=str(uuid.uuid4()), elements=[ParsedElement(type="text", text=REPORT)]
    )
    document = upload(services, "evil.html", REPORT)
    services.overrides[document.upload_key] = {
        "status": "ok",
        "kind": "html",
        "elements": foreign.model_dump(mode="json"),
    }
    report, _ = run(services, [document])
    assert [o.reason for o in report.outcomes] == ["parse_failed"]
    assert stored(services) == {}


@pytest.mark.parametrize("code", ["forbidden", "mcp_unavailable"])
def test_access_and_infrastructure_errors_stop_the_pipeline(services: Services, code: str) -> None:
    document = upload(services, "report.html", REPORT)
    services.overrides[document.upload_key] = ServiceError(code, "нет связи")
    with pytest.raises(ServiceError):
        run(services, [document])


def test_slide_context_from_indexed_documents(services: Services) -> None:
    run(services, [upload(services, "report.html", REPORT), upload(services, "plan.html", OTHER)])
    builder = ContextBuilder(services, budget_tokens=200)
    context = builder.build(ctx(), JOB, "как изменилась выручка компании")
    assert context.chunks
    assert "Выручка" in context.chunks[0].text
    assert context.chunks[0].source == "report.html"
    assert context.chunks[0].ref == "c1"
    assert set(context.refs) == {c.ref for c in context.chunks}
    assert context.tokens <= 200
    assert context.render().startswith('<chunks>\n  <chunk id="c1" source="report.html"')


def test_other_owner_sees_nothing(services: Services) -> None:
    run(services, [upload(services, "report.html", REPORT)])
    assert ContextBuilder(services).build(ctx(owner="bob"), JOB, "выручка").chunks == []
