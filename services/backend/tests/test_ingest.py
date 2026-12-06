"""Этап 6: конвейер документов (parse → Quality Gate → чанки → индекс) на фейках портов."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.core.chunking import ChunkingConfig
from app.core.context import ContextBuilder
from app.core.ingest import DocumentPipeline
from app.core.ports import ModelServiceError, NewDocument, RunContext
from app.core.quality import QualityConfig
from pptxgen_contracts.parsed import ParsedElement, ParsedElements, elements_key

OWNER = "alice"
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


class Models(FakeModelClient):
    """Фейк с настраиваемыми ответами parse_document по имени файла."""

    def __init__(self, files: MemoryFileStore) -> None:
        super().__init__(files)
        self.overrides: dict[str, Any] = {}

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "parse_document":
            override = self.overrides.get(arguments["key"].rsplit("/", 1)[-1].split("-", 1)[-1])
            if isinstance(override, Exception):
                raise override
            if callable(override):
                return dict(override(arguments))
            if override is not None:
                self.calls.append((ctx.step, name, arguments))
                return dict(override)
        return super().call_tool(ctx, name, arguments)


@pytest.fixture
def env() -> dict[str, Any]:
    repo, files = MemoryRepository(), MemoryFileStore()
    models = Models(files)
    job = repo.create_job(OWNER, "Сделай презентацию по документам")
    pipeline = DocumentPipeline(
        repo,
        files,
        models,
        ChunkingConfig(target_min=10, target_max=40, min_tokens=5, max_tokens=60),
        QualityConfig(min_text_chars=60),
    )
    return {"repo": repo, "files": files, "models": models, "job": job, "pipeline": pipeline}


def ctx(job_id: uuid.UUID) -> RunContext:
    return RunContext(OWNER, uuid.uuid4(), job_id, Decimal("0.20"), step="ingest")


def upload(env: dict[str, Any], name: str, content: str) -> uuid.UUID:
    key = f"uploads/{OWNER}/{env['job'].id}/{uuid.uuid4().hex}-{name}"
    env["files"].put(key, content.encode(), "application/octet-stream")
    doc = env["repo"].add_document(
        OWNER,
        env["job"].id,
        NewDocument(name, "text/html", len(content), uuid.uuid4().hex * 2, key, status="clean"),
    )
    return doc.id  # type: ignore[no-any-return]


def run(env: dict[str, Any]) -> Any:
    return env["pipeline"].run(ctx(env["job"].id), env["job"].id)


def test_documents_become_chunks_and_points(env: dict[str, Any]) -> None:
    first, second = upload(env, "report.html", REPORT), upload(env, "plan.html", OTHER)
    report = run(env)
    assert [o.status for o in report.outcomes] == ["indexed", "indexed"]
    chunks = env["repo"].list_chunks(OWNER, env["job"].id)
    assert {c.document_id for c in chunks} == {first, second}
    assert report.chunks == len(chunks)
    assert all(c.language == "ru" for c in chunks)
    documents = {d.id: d for d in env["repo"].list_documents(OWNER, env["job"].id)}
    assert documents[first].status == "indexed"
    assert documents[first].language == "ru"
    points = env["models"].index[(OWNER, str(env["job"].id))]
    assert set(points) == {str(c.id) for c in chunks}
    point = points[str(chunks[0].id)]
    assert point.text.startswith("Документ\n")  # путь заголовков в представлении для эмбеддинга
    assert [c[1] for c in env["models"].calls].count("index_chunks") == 2


def test_rerun_is_idempotent(env: dict[str, Any]) -> None:
    upload(env, "report.html", REPORT)
    run(env)
    before = [c.id for c in env["repo"].list_chunks(OWNER, env["job"].id)]
    points_before = set(env["models"].index[(OWNER, str(env["job"].id))])
    run(env)
    assert [c.id for c in env["repo"].list_chunks(OWNER, env["job"].id)] == before
    assert set(env["models"].index[(OWNER, str(env["job"].id))]) == points_before


def test_bad_documents_rejected_with_reason_others_continue(env: dict[str, Any]) -> None:
    good = upload(env, "report.html", REPORT)
    upload(env, "locked.pdf", "x")
    upload(env, "scan.pdf", "x")
    upload(env, "german.html", GERMAN)
    upload(env, "copy.html", REPORT + "\n\nстр. 1")
    upload(env, "broken.docx", "x")
    models: Models = env["models"]
    models.overrides["locked.pdf"] = {"status": "rejected", "reason": "encrypted"}
    models.overrides["scan.pdf"] = lambda args: scanned(env, args)
    models.overrides["broken.docx"] = ModelServiceError("tool_error", "Docling упал", 502)
    report = run(env)
    reasons = {o.filename: o.reason for o in report.rejected}
    assert reasons == {
        "locked.pdf": "encrypted",
        "scan.pdf": "no_text",
        "german.html": "language",
        "copy.html": "duplicate",
        "broken.docx": "parse_failed",
    }
    assert [o.document_id for o in report.indexed] == [good]
    documents = env["repo"].list_documents(OWNER, env["job"].id)
    assert {d.filename: d.reject_reason for d in documents if d.status == "rejected"} == reasons
    assert {c.document_id for c in env["repo"].list_chunks(OWNER, env["job"].id)} == {good}
    assert all(o.message for o in report.rejected)


def scanned(env: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    owner, doc = args["key"].split("/")[1], args["document_id"]
    elements = ParsedElements(document_id=doc, elements=[ParsedElement(type="text", text="7")])
    env["files"].put(elements_key(owner, doc), elements.model_dump_json().encode())
    return {"status": "ok", "kind": "pdf", "elements_key": elements_key(owner, doc)}


def test_foreign_elements_key_is_not_trusted(env: dict[str, Any]) -> None:
    """Ответ инструмента указывает на элементы чужого владельца — документ отсеивается."""
    victim_doc = str(uuid.uuid4())
    foreign = ParsedElements(
        document_id=victim_doc, elements=[ParsedElement(type="text", text=REPORT)]
    )
    env["files"].put(elements_key("bob", victim_doc), foreign.model_dump_json().encode())
    upload(env, "evil.html", REPORT)
    env["models"].overrides["evil.html"] = {
        "status": "ok",
        "kind": "html",
        "elements_key": elements_key("bob", victim_doc),
    }
    report = run(env)
    assert [o.reason for o in report.outcomes] == ["parse_failed"]
    assert env["repo"].list_chunks(OWNER, env["job"].id) == []


def test_infrastructure_errors_stop_the_pipeline(env: dict[str, Any]) -> None:
    upload(env, "report.html", REPORT)
    env["models"].overrides["report.html"] = ModelServiceError("llm_unavailable", "нет связи")
    with pytest.raises(ModelServiceError):
        run(env)


def test_previously_indexed_document_rejected_on_rerun_loses_chunks(env: dict[str, Any]) -> None:
    upload(env, "report.html", REPORT)
    run(env)
    env["models"].overrides["report.html"] = {"status": "rejected", "reason": "broken"}
    run(env)
    assert env["repo"].list_chunks(OWNER, env["job"].id) == []


def test_slide_context_from_indexed_documents(env: dict[str, Any]) -> None:
    upload(env, "report.html", REPORT)
    upload(env, "plan.html", OTHER)
    run(env)
    builder = ContextBuilder(env["repo"], env["models"], budget_tokens=200)
    context = builder.build(ctx(env["job"].id), env["job"].id, "как изменилась выручка компании")
    assert context.chunks
    assert "Выручка" in context.chunks[0].text
    assert context.chunks[0].source == "report.html"
    assert context.chunks[0].ref == "c1"
    assert set(context.refs) == {c.ref for c in context.chunks}
    assert context.tokens <= 200
    assert context.render().startswith('<chunks>\n  <chunk id="c1" source="report.html"')
