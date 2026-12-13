"""Сквозной прогон: все три сценария через API отдают .pptx и PNG — через backend.

backend (API, SqlRepository в Postgres, S3FileStore в SeaweedFS) → llm (граф, чекпоинты в базе
checkpoints) → models (fake-провайдер) и mcp (доступ у backend; то же S3, настоящие LibreOffice
и Docling, Retriever в Qdrant). Файлы браузер берёт у backend: в S3 он не ходит. Editor-агент
сценария 2 — сценарный ответ (fake-провайдер не знает, что править).
"""

import io
import json
import os
import shutil
import uuid
import warnings
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.sql_repository import SqlRepository
from app.db import migrate
from app.db.engine import make_engine
from app.main import make_filestore
from app.settings import Settings
from fastapi.testclient import TestClient
from llm_engine.db import migrate as llm_migrate
from llm_engine.ports import RunContext
from llm_engine.settings import Settings as LlmSettings
from mcp_service.decks.checks import check_deck
from mcp_service.parsing import ParseConfig
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from mcp_service.storage import S3Storage
from PIL import Image
from pptx import Presentation
from pptxgen_contracts.models_api import ChatResponse, Usage
from pydantic import SecretStr
from stack import build_stack

DOCLING = os.environ.get("TEST_DOCLING_PYTHON", "")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DOCLING, reason="нет TEST_DOCLING_PYTHON"),
    pytest.mark.skipif(shutil.which("soffice") is None, reason="нет LibreOffice"),
]
DENSE, COLBERT = 64, 16
REPORT = """<!doctype html><html><body><h1>Годовой отчёт 2025</h1>
<h2>Финансы</h2><p>Выручка компании выросла на 12% и составила 4,8 млрд рублей благодаря росту
продаж в регионах. Чистая прибыль снизилась на 3% из-за расходов на логистику.</p>
<h2>Персонал</h2><p>Текучесть персонала сократилась с 18% до 11% после внедрения программы
наставничества, средняя заработная плата выросла на 9%.</p></body></html>"""


@pytest.fixture
def api(pg: Any, s3: Any, qdrant: Any) -> Iterator[tuple[TestClient, dict[str, str]]]:
    from qdrant_client import QdrantClient

    bucket = f"pptxgen-e2e-{uuid.uuid4().hex[:8]}"
    settings = Settings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        app_db_password=SecretStr(pg.app_password),
        jwt_secret=SecretStr("s" * 40),
        s3_endpoint=s3.endpoint,
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket=bucket,
    )
    engine = make_engine(settings)
    migrate.upgrade(engine)
    llm = LlmSettings(pg_host=pg.host, pg_port=pg.port, llm_db_password=SecretStr(pg.llm_password))
    llm_migrate.setup_checkpointer(llm.checkpoints_conninfo())
    checkpointer, pool = llm_migrate.make_checkpointer(llm.checkpoints_conninfo())
    files = make_filestore(settings)
    files.ensure_bucket()

    spec = CollectionSpec(f"e2e_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        admin = QdrantClient(url=qdrant.url, api_key=qdrant.api_key)
    admin.create_collection(
        spec.name,
        vectors_config=spec.vectors_config(),
        sparse_vectors_config=spec.sparse_vectors_config(),
    )
    client_q = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False)
    state = ServiceState(
        storage=S3Storage(s3.endpoint, s3.access_key, s3.secret_key, bucket),
        parse_config=ParseConfig(python=DOCLING, artifacts="", timeout_s=180),
        qdrant=client_q,
        collection=spec.name,
        spec=spec,
        tool_timeout_s=180,
    )
    state.retriever = Retriever(client_q, spec, state.cache)
    stack = build_stack(
        files=files,
        repo=SqlRepository(engine),
        mcp_state=state,
        checkpointer=checkpointer,
        autostart=True,
        models_settings={"dense_dim": DENSE, "colbert_dim": COLBERT},
    )
    original = stack.gateway.chat

    def chat(ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any) -> Any:
        if ctx.step == "edit:plan":
            plan = {"operations": [{"op": "set_notes", "slide": 2, "notes": "Сказать про рост"}]}
            return ChatResponse(
                content=json.dumps(plan, ensure_ascii=False), model="s", usage=Usage()
            )
        return original(ctx, role, messages, **kw)

    stack.gateway.chat = chat  # type: ignore[method-assign]
    headers = stack.login()
    yield stack.backend, headers
    stack.close()
    admin.delete_collection(spec.name)
    admin.close()
    pool.close()
    engine.dispose()


def outputs(
    client: TestClient, headers: dict[str, str], job_id: str
) -> tuple[bytes, list[bytes], dict[str, Any]]:
    job = client.get(f"/jobs/{job_id}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    current = presentation["current_version_id"]
    version = next(v for v in presentation["versions"] if v["id"] == current)
    link = client.get(f"/versions/{current}/download", headers=headers).json()["url"]
    response = client.get(link, headers=headers)  # файл отдаёт backend, а не S3
    assert response.status_code == 200
    pptx = response.content
    links = client.get(f"/versions/{current}/previews", headers=headers).json()["urls"]
    pngs = []
    for url in links:
        image = client.get(url, headers=headers)
        assert image.status_code == 200
        pngs.append(image.content)
    return pptx, pngs, version


def assert_previews(pptx: bytes, pngs: list[bytes], version: dict[str, Any]) -> None:
    slides = len(Presentation(io.BytesIO(pptx)).slides)
    assert len(pngs) == slides == version["preview_count"]
    for png in pngs:
        with Image.open(io.BytesIO(png)) as image:
            assert image.format == "PNG"
            low, high = image.convert("L").getextrema()
            assert low != high  # не пустой кадр


def test_all_three_scenarios_give_pptx_and_png_through_backend(
    api: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = api

    # сценарий 1: с нуля
    created = client.post(
        "/jobs", data={"text": "Презентация про чай на 3 слайда"}, headers=headers
    )
    pptx, pngs, version = outputs(client, headers, created.json()["id"])
    assert check_deck(pptx, 3) == []
    assert_previews(pptx, pngs, version)

    # сценарий 3: по документу (Docling → чанки → Qdrant → слайды)
    created = client.post(
        "/jobs",
        data={"text": "Сделай презентацию по документу о выручке на 2 слайда"},
        files=[("files", ("report.html", REPORT.encode(), "text/html"))],
        headers=headers,
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    pptx, pngs, version = outputs(client, headers, job_id)
    assert check_deck(pptx, 2) == []
    assert_previews(pptx, pngs, version)
    documents = client.get(f"/jobs/{job_id}/documents", headers=headers).json()
    assert [d["status"] for d in documents] == ["indexed"]

    # сценарий 2: правка только что скачанного .pptx
    created = client.post(
        "/jobs",
        data={"text": "Добавь заметки ко второму слайду"},
        files=[("files", ("deck.pptx", pptx, "application/octet-stream"))],
        headers=headers,
    )
    assert created.status_code == 201, created.text
    edited, pngs, version = outputs(client, headers, created.json()["id"])
    assert version["version_no"] == 2
    assert_previews(edited, pngs, version)
    deck = Presentation(io.BytesIO(edited))
    assert deck.slides[1].notes_slide.notes_text_frame.text == "Сказать про рост"
