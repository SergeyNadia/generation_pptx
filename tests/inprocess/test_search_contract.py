"""Этап 5: контракт поиска порта ModelClient — FakeModelClient и HttpModelClient одинаковы.

http: backend (HttpModelClient) → llm (/v1/index, /v1/search, fake-кодировщики) → mcp →
настоящий Qdrant. Это критерий готовности этапа: backend индексирует чанки и ищет через llm.
"""

import uuid
import warnings
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import FakeModelClient, MemoryFileStore
from app.core.ports import ModelClient, ModelServiceError, RunContext
from fastapi.testclient import TestClient
from llm_service.main import create_app as create_llm
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.server import ServiceState, build_server
from pptxgen_contracts.llm_api import IndexChunk
from pydantic import SecretStr

TOKEN = "search-token"
DENSE, COLBERT = 128, 32
TEXTS = {
    "revenue": "Выручка компании выросла на 12% благодаря продажам в регионах.",
    "staff": "Текучесть персонала сократилась после программы наставничества.",
    "eco": "Выбросы CO2 снижены за счёт перехода на электротранспорт.",
}


def llm_app(state: ServiceState) -> Any:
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
    return create_llm(settings, run_startup=False, service=service)


@pytest.fixture(params=["fake", pytest.param("http", marks=pytest.mark.integration)])
def models(request: pytest.FixtureRequest) -> Iterator[ModelClient]:
    if request.param == "fake":
        yield FakeModelClient(MemoryFileStore())
        return
    from qdrant_client import QdrantClient

    qdrant = request.getfixturevalue("qdrant")
    spec = CollectionSpec(f"contract_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    with warnings.catch_warnings():  # ключ по HTTP — тестовый Qdrant на 127.0.0.1
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        admin = QdrantClient(url=qdrant.url, api_key=qdrant.api_key)
    # коллекцию создаёт mcp при старте; здесь — тем же кодом, но синхронно через его спецификацию
    admin.create_collection(
        spec.name,
        vectors_config=spec.vectors_config(),
        sparse_vectors_config=spec.sparse_vectors_config(),
    )
    # REST-клиент: соединения откроются в цикле событий TestClient, а не в цикле pytest
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False)
    state = ServiceState(qdrant=client, collection=spec.name, spec=spec)
    with TestClient(llm_app(state)) as llm:
        yield HttpModelClient("http://llm", TOKEN, client=llm)
    admin.delete_collection(spec.name)
    admin.close()


def ctx(owner: str = "alice", job: uuid.UUID | None = None) -> RunContext:
    return RunContext(owner, uuid.uuid4(), job or uuid.uuid4(), Decimal("0.20"), step="search")


def chunks(job: str) -> list[IndexChunk]:
    return [
        IndexChunk(
            chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job}/{name}")),
            job_id=job,
            document_id="doc",
            ordinal=n,
            tokens=20,
            text=text,
        )
        for n, (name, text) in enumerate(TEXTS.items())
    ]


def test_index_then_search_finds_relevant_first(models: ModelClient) -> None:
    job = str(uuid.uuid4())
    items = chunks(job)
    assert models.index_chunks(ctx(), items) == len(items)
    hits = models.search_chunks(ctx(), "как изменилась выручка", job, top_k=3)
    assert hits
    assert hits[0].chunk_id == items[0].chunk_id
    assert all(hits[i].score >= hits[i + 1].score for i in range(len(hits) - 1))


def test_search_is_scoped_by_owner_and_job(models: ModelClient) -> None:
    job = str(uuid.uuid4())
    models.index_chunks(ctx("alice"), chunks(job))
    assert models.search_chunks(ctx("bob"), "выручка", job) == []
    assert models.search_chunks(ctx("alice"), "выручка", str(uuid.uuid4())) == []


def test_reindex_does_not_duplicate(models: ModelClient) -> None:
    job = str(uuid.uuid4())
    for _ in range(2):
        models.index_chunks(ctx(), chunks(job))
    hits = models.search_chunks(ctx(), "выручка персонал выбросы", job, top_k=10)
    assert len(hits) == len({h.chunk_id for h in hits}) == len(TEXTS)


def test_embed_returns_same_width_vectors(models: ModelClient) -> None:
    vectors = models.embed(ctx(), ["выручка", "персонал", "выбросы"], mode="query")
    assert len(vectors) == 3
    assert len({len(v) for v in vectors}) == 1


def test_http_search_without_qdrant_is_clear_error() -> None:
    """mcp без Qdrant: backend получает ModelServiceError, а не падение."""
    with TestClient(llm_app(ServiceState())) as llm:
        models = HttpModelClient("http://llm", TOKEN, client=llm)
        with pytest.raises(ModelServiceError):
            models.search_chunks(ctx(), "выручка", "job")
