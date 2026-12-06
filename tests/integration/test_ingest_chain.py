"""Этап 6, интеграция: документ превращается в чанки в Postgres и точки в Qdrant.

backend (DocumentPipeline, HttpModelClient) → llm (/v1/tools/parse_document, /v1/tokens,
/v1/embed, /v1/index; fake-кодировщики) → mcp (настоящий Docling, общее с backend хранилище
файлов) → настоящий Qdrant. Затем сценарий 3 получает контекст для слайда.
Нужны TEST_DOCLING_PYTHON (интерпретатор с Docling), TEST_QDRANT_* и TEST_PG_ADMIN_DSN.
"""

import os
import uuid
import warnings
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import MemoryFileStore
from app.adapters.sql_repository import SqlRepository
from app.core.context import ContextBuilder
from app.core.ingest import DocumentPipeline
from app.core.ports import NewDocument, RunContext
from app.db import migrate
from app.db.engine import make_engine
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.main import create_app as create_llm
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.parsing import ParseConfig
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.server import ServiceState, build_server
from pptxgen_contracts.storage_keys import validate_key
from pydantic import SecretStr

DOCLING = os.environ.get("TEST_DOCLING_PYTHON", "")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DOCLING, reason="нет TEST_DOCLING_PYTHON"),
]
TOKEN = "ingest-token"
DENSE, COLBERT = 64, 16
OWNER = "alice"

RU = """<!doctype html><html><body>
<h1>Годовой отчёт 2025</h1>
<h2>1. Финансовые итоги</h2>
<p>Выручка компании выросла на 12% и составила 4,8 млрд рублей благодаря росту продаж
в регионах. Наибольший вклад дали Урал и Поволжье.</p>
<p>Чистая прибыль снизилась на 3% из-за увеличения расходов на логистику и курсовых разниц.</p>
<h2>2. Выручка по регионам</h2>
<table><tr><th>Регион</th><th>Выручка, млн руб.</th><th>Рост</th></tr>
{rows}
</table>
<h2>3. Персонал</h2>
<p>Текучесть персонала за год сократилась с 18% до 11% после внедрения программы
наставничества. Средняя заработная плата увеличилась на 9%.</p>
</body></html>"""
EN = """<!doctype html><html><body><h1>Annual report</h1>
<p>The revenue of the company grew by twelve percent thanks to the growth of the sales in the
regions. The net profit fell because of the logistics costs and the currency exchange.</p>
<p>The staff turnover fell from 18% to 11% after the launch of the mentoring programme.</p>
</body></html>"""
DE = """<!doctype html><html><body><h1>Jahresbericht</h1>
<p>Der Umsatz des Unternehmens stieg um zwölf Prozent dank des Wachstums der Verkäufe in den
Regionen. Der Nettogewinn sank wegen der Logistikkosten und der Wechselkurse deutlich.</p>
<p>Die Fluktuation der Mitarbeiter sank nach der Einführung des Mentorenprogramms von achtzehn
auf elf Prozent, und das Durchschnittsgehalt stieg um neun Prozent.</p>
</body></html>"""


def ru_report(regions: int = 120) -> str:
    rows = "\n".join(
        f"<tr><td>Регион {i}</td><td>{100 + i * 7}</td><td>{i % 9}%</td></tr>"
        for i in range(regions)
    )
    return RU.format(rows=rows)


class SharedFiles:
    """mcp читает и пишет те же объекты, что backend (как общий бакет SeaweedFS)."""

    def __init__(self, files: MemoryFileStore) -> None:
        self.files = files

    def get(self, key: str, allowed: tuple[str, ...]) -> bytes:
        return self.files.get(validate_key(key, allowed))

    def put(self, key: str, data: bytes, content_type: str, allowed: tuple[str, ...]) -> None:
        self.files.put(validate_key(key, allowed), data, content_type)


@pytest.fixture
def chain(pg: Any, qdrant: Any) -> Iterator[dict[str, Any]]:
    from qdrant_client import QdrantClient

    engine = make_engine(
        BackendSettings(
            pg_host=pg.host, pg_port=pg.port, app_db_password=SecretStr(pg.app_password)
        )
    )
    migrate.upgrade(engine)
    repo = SqlRepository(engine)
    files = MemoryFileStore()
    spec = CollectionSpec(f"ingest_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        admin = QdrantClient(url=qdrant.url, api_key=qdrant.api_key)
    admin.create_collection(
        spec.name,
        vectors_config=spec.vectors_config(),
        sparse_vectors_config=spec.sparse_vectors_config(),
    )
    state = ServiceState(
        storage=SharedFiles(files),
        parse_config=ParseConfig(python=DOCLING, artifacts="", timeout_s=180),
        qdrant=make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False),
        collection=spec.name,
        spec=spec,
    )
    settings = LlmSettings(
        llm_service_token=SecretStr(TOKEN),
        llm_provider_mode="fake",
        dense_dim=DENSE,
        colbert_dim=COLBERT,
    )
    service = LlmService(
        settings,
        build_roles(settings),
        FakeProvider(),
        MemoryUsageStore(),
        MemoryTracer(),
        LocalToolCaller(build_server(state)),
    )
    with TestClient(create_llm(settings, run_startup=False, service=service)) as llm:
        models = HttpModelClient("http://llm", TOKEN, client=llm)
        job = repo.create_job(OWNER, "Сделай презентацию по документам")
        yield {
            "repo": repo,
            "files": files,
            "models": models,
            "job": job,
            "admin": admin,
            "spec": spec,
            "pipeline": DocumentPipeline(repo, files, models),
        }
    admin.delete_collection(spec.name)
    admin.close()
    engine.dispose()


def upload(chain: dict[str, Any], name: str, content: str) -> uuid.UUID:
    job = chain["job"]
    key = f"uploads/{OWNER}/{job.id}/{uuid.uuid4()}.html"
    data = content.encode()
    chain["files"].put(key, data, "text/html")
    doc = chain["repo"].add_document(
        OWNER, job.id, NewDocument(name, "text/html", len(data), uuid.uuid4().hex * 2, key, "clean")
    )
    return doc.id  # type: ignore[no-any-return]


def ctx(chain: dict[str, Any]) -> RunContext:
    return RunContext(OWNER, uuid.uuid4(), chain["job"].id, Decimal("0.20"), step="ingest")


def qdrant_count(chain: dict[str, Any]) -> int:
    return int(chain["admin"].count(chain["spec"].name, exact=True).count)


def test_documents_to_chunks_points_and_slide_context(chain: dict[str, Any]) -> None:
    ru = upload(chain, "Отчёт.html", ru_report())
    en = upload(chain, "Report.html", EN)
    upload(chain, "Bericht.html", DE)
    upload(chain, "Отчёт (копия).html", ru_report().replace("<h1>", "<h1>Копия. "))
    report = chain["pipeline"].run(ctx(chain), chain["job"].id)

    statuses = {o.filename: (o.status, o.reason) for o in report.outcomes}
    assert statuses == {
        "Отчёт.html": ("indexed", None),
        "Report.html": ("indexed", None),
        "Bericht.html": ("rejected", "language"),
        "Отчёт (копия).html": ("rejected", "duplicate"),
    }
    chunks = chain["repo"].list_chunks(OWNER, chain["job"].id)
    assert {c.document_id for c in chunks} == {ru, en}
    assert qdrant_count(chain) == len(chunks)
    tables = [c for c in chunks if c.element_type == "table"]
    assert len(tables) >= 2  # 120 строк не влезают в 512 токенов и режутся на группы
    for chunk in tables:
        assert chunk.text.splitlines()[0] == "| Регион | Выручка, млн руб. | Рост |"
        assert chunk.heading_path[-1] == "2. Выручка по регионам"
    assert all(c.token_count <= 512 for c in chunks)
    by_doc = {d.id: d for d in chain["repo"].list_documents(OWNER, chain["job"].id)}
    assert (by_doc[ru].language, by_doc[en].language) == ("ru", "en")

    context = ContextBuilder(chain["repo"], chain["models"], budget_tokens=1500).build(
        ctx(chain), chain["job"].id, "Как изменилась выручка компании?"
    )
    assert context.chunks
    assert any("Выручка компании выросла" in c.text for c in context.chunks[:3])
    assert context.chunks[0].source in {"Отчёт.html", "Report.html"}
    assert '<chunk id="c1"' in context.render()


def test_reprocessing_does_not_duplicate(chain: dict[str, Any]) -> None:
    upload(chain, "Отчёт.html", ru_report())
    chain["pipeline"].run(ctx(chain), chain["job"].id)
    first = [c.id for c in chain["repo"].list_chunks(OWNER, chain["job"].id)]
    points = qdrant_count(chain)
    chain["pipeline"].run(ctx(chain), chain["job"].id)
    assert [c.id for c in chain["repo"].list_chunks(OWNER, chain["job"].id)] == first
    assert qdrant_count(chain) == points == len(first)
