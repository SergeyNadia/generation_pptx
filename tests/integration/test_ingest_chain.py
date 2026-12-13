"""Интеграция: документ превращается в точки Qdrant с текстом в payload (схема 3.2a).

llm (DocumentPipeline, шлюз) → mcp (доступ у backend; настоящий Docling, общее с backend
хранилище файлов; Retriever) и models (/v1/tokens, /v1/encode; fake-кодировщики) → настоящий
Qdrant. Затем сценарий 3 получает контекст для слайда (search_chunks).
Нужны TEST_DOCLING_PYTHON (интерпретатор с Docling), TEST_QDRANT_* и TEST_PG_ADMIN_DSN.
"""

import os
import uuid
import warnings
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.memory import MemoryFileStore
from app.adapters.sql_repository import SqlRepository
from app.db import migrate
from app.db.engine import make_engine
from app.settings import Settings as BackendSettings
from llm_engine.core.context import ContextBuilder
from llm_engine.core.ingest import DocumentPipeline
from llm_engine.ports import RunContext
from mcp_service.parsing import ParseConfig
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from pptxgen_contracts.engine_api import JobDocument
from pydantic import SecretStr
from stack import BackendFilesForMcp, build_stack

DOCLING = os.environ.get("TEST_DOCLING_PYTHON", "")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DOCLING, reason="нет TEST_DOCLING_PYTHON"),
]
DENSE, COLBERT = 64, 16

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


@pytest.fixture
def chain(pg: Any, qdrant: Any) -> Iterator[dict[str, Any]]:
    from qdrant_client import QdrantClient

    engine = make_engine(
        BackendSettings(
            pg_host=pg.host, pg_port=pg.port, app_db_password=SecretStr(pg.app_password)
        )
    )
    migrate.upgrade(engine)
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
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False)
    state = ServiceState(
        storage=BackendFilesForMcp(files),
        parse_config=ParseConfig(python=DOCLING, artifacts="", timeout_s=180),
        qdrant=client,
        collection=spec.name,
        spec=spec,
    )
    state.retriever = Retriever(client, spec, state.cache)
    stack = build_stack(
        files=files,
        repo=SqlRepository(engine),
        mcp_state=state,
        models_settings={"dense_dim": DENSE, "colbert_dim": COLBERT},
    )
    run = stack.run_context(f"alice-{uuid.uuid4().hex[:6]}", "from_docs", step="ingest")
    yield {
        "files": files,
        "gateway": stack.gateway,
        "ctx": run,
        "admin": admin,
        "spec": spec,
        "pipeline": DocumentPipeline(stack.gateway),
    }
    stack.close()
    admin.delete_collection(spec.name)
    admin.close()
    engine.dispose()


def upload(chain: dict[str, Any], name: str, content: str) -> JobDocument:
    ctx: RunContext = chain["ctx"]
    document_id = uuid.uuid4()
    key = f"uploads/{ctx.owner_id}/{ctx.job_id}/{document_id.hex}.html"
    chain["files"].put(key, content.encode(), "text/html")
    return JobDocument(id=document_id, filename=name, media_type="text/html", upload_key=key)


def payloads(chain: dict[str, Any]) -> list[dict[str, Any]]:
    points, _ = chain["admin"].scroll(chain["spec"].name, limit=10_000, with_payload=True)
    return [p.payload for p in points]


def test_documents_to_points_and_slide_context(chain: dict[str, Any]) -> None:
    ru = upload(chain, "Отчёт.html", ru_report())
    en = upload(chain, "Report.html", EN)
    documents = [
        ru,
        en,
        upload(chain, "Bericht.html", DE),
        upload(chain, "Отчёт (копия).html", ru_report().replace("<h1>", "<h1>Копия. ")),
    ]
    updates: list[Any] = []
    report = chain["pipeline"].run(chain["ctx"], documents, updates.append)

    statuses = {o.filename: (o.status, o.reason) for o in report.outcomes}
    assert statuses == {
        "Отчёт.html": ("indexed", None),
        "Report.html": ("indexed", None),
        "Bericht.html": ("rejected", "language"),
        "Отчёт (копия).html": ("rejected", "duplicate"),
    }
    stored = payloads(chain)
    assert {p["document_id"] for p in stored} == {str(ru.id), str(en.id)}
    assert len(stored) == report.chunks
    tables = [p for p in stored if p["element_type"] == "table"]
    assert len(tables) >= 2  # 120 строк не влезают в 512 токенов и режутся на группы
    for point in tables:
        assert point["text"].splitlines()[0] == "| Регион | Выручка, млн руб. | Рост |"
        assert point["headings"][-1] == "2. Выручка по регионам"
    assert all(p["tokens"] <= 512 for p in stored)
    languages = {u.id: u.language for u in updates if u.status == "indexed"}
    assert (languages[ru.id], languages[en.id]) == ("ru", "en")

    context = ContextBuilder(chain["gateway"], budget_tokens=1500).build(
        chain["ctx"], chain["ctx"].job_id, "Как изменилась выручка компании?"
    )
    assert context.chunks
    assert any("Выручка компании выросла" in c.text for c in context.chunks[:3])
    assert context.chunks[0].source in {"Отчёт.html", "Report.html"}
    assert '<chunk id="c1"' in context.render()


def test_reprocessing_does_not_duplicate(chain: dict[str, Any]) -> None:
    document = upload(chain, "Отчёт.html", ru_report())
    chain["pipeline"].run(chain["ctx"], [document])
    first = sorted(p["chunk_id"] for p in payloads(chain))
    chain["pipeline"].run(chain["ctx"], [document])
    assert sorted(p["chunk_id"] for p in payloads(chain)) == first
