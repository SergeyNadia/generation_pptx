"""Этап 9, сквозной прогон: все три сценария через API отдают .pptx и PNG по подписанным ссылкам.

backend (API, SqlRepository в Postgres, S3FileStore в SeaweedFS, PostgresSaver) →
HttpModelClient → llm (fake-провайдер) → mcp (то же S3, настоящие LibreOffice и Docling,
Qdrant). Ссылки скачиваются обычным HTTP-запросом, как это сделает браузер.
Editor-агент сценария 2 — сценарный ответ (fake-провайдер не знает, что править).
"""

import io
import json
import os
import shutil
import urllib.error
import urllib.request
import uuid
import warnings
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.sql_repository import SqlRepository
from app.api.deps import Container
from app.core.checks import check_deck
from app.core.ports import RunContext
from app.db import migrate
from app.db.engine import make_engine
from app.main import create_app, make_checkpointer, make_filestore
from app.settings import Settings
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
from mcp_service.storage import S3Storage
from PIL import Image
from pptx import Presentation
from pptxgen_contracts.llm_api import ChatResponse, Usage
from pydantic import SecretStr

DOCLING = os.environ.get("TEST_DOCLING_PYTHON", "")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DOCLING, reason="нет TEST_DOCLING_PYTHON"),
    pytest.mark.skipif(shutil.which("soffice") is None, reason="нет LibreOffice"),
]
TOKEN = "e2e-token"
DENSE, COLBERT = 64, 16
REPORT = """<!doctype html><html><body><h1>Годовой отчёт 2025</h1>
<h2>Финансы</h2><p>Выручка компании выросла на 12% и составила 4,8 млрд рублей благодаря росту
продаж в регионах. Чистая прибыль снизилась на 3% из-за расходов на логистику.</p>
<h2>Персонал</h2><p>Текучесть персонала сократилась с 18% до 11% после внедрения программы
наставничества, средняя заработная плата выросла на 9%.</p></body></html>"""


class ScriptedEditor(HttpModelClient):
    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        if ctx.step == "edit:plan":
            plan = {"operations": [{"op": "set_notes", "slide": 2, "notes": "Сказать про рост"}]}
            return ChatResponse(
                content=json.dumps(plan, ensure_ascii=False), model="s", usage=Usage()
            )
        return super().chat(ctx, role, messages, **kw)


def fetch(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 — тестовый адрес
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""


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
        s3_public_endpoint=s3.public_endpoint,
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket=bucket,
    )
    engine = make_engine(settings)
    migrate.upgrade(engine)
    migrate.setup_checkpointer(settings.checkpoints_conninfo())
    checkpointer, pool = make_checkpointer(settings.checkpoints_conninfo())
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
    state = ServiceState(
        storage=S3Storage(s3.endpoint, s3.access_key, s3.secret_key, bucket),
        parse_config=ParseConfig(python=DOCLING, artifacts="", timeout_s=180),
        qdrant=make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False),
        collection=spec.name,
        spec=spec,
        tool_timeout_s=180,
    )
    llm_settings = LlmSettings(
        llm_service_token=SecretStr(TOKEN),
        llm_provider_mode="fake",
        dense_dim=DENSE,
        colbert_dim=COLBERT,
    )
    service = LlmService(
        llm_settings,
        build_roles(llm_settings),
        FakeProvider(),
        MemoryUsageStore(),
        MemoryTracer(),
        LocalToolCaller(build_server(state)),
    )
    with TestClient(create_llm(llm_settings, run_startup=False, service=service)) as llm:
        container = Container(
            settings,
            SqlRepository(engine),
            files,
            ScriptedEditor("http://llm", TOKEN, client=llm),
            checkpointer=checkpointer,
        )
        client = TestClient(create_app(settings, run_startup=False, container=container))
        client.post("/auth/register", json={"login": "alice", "password": "password123"})
        token = client.post("/auth/login", json={"login": "alice", "password": "password123"})
        yield client, {"Authorization": f"Bearer {token.json()['access_token']}"}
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
    status, pptx = fetch(client.get(f"/versions/{current}/download", headers=headers).json()["url"])
    assert status == 200
    links = client.get(f"/versions/{current}/previews", headers=headers).json()["urls"]
    pngs = []
    for url in links:
        status, png = fetch(url)
        assert status == 200
        pngs.append(png)
    return pptx, pngs, version


def assert_previews(pptx: bytes, pngs: list[bytes], version: dict[str, Any]) -> None:
    slides = len(Presentation(io.BytesIO(pptx)).slides)
    assert len(pngs) == slides == version["preview_count"]
    for png in pngs:
        with Image.open(io.BytesIO(png)) as image:
            assert image.format == "PNG"
            low, high = image.convert("L").getextrema()
            assert low != high  # не пустой кадр


def test_all_three_scenarios_give_pptx_and_png_by_links(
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
