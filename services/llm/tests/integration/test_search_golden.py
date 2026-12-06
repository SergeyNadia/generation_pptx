"""Этап 5, интеграция: /v1/index и /v1/search через mcp на настоящем Qdrant (fake-кодировщики).

Проверяется весь путь llm → mcp → Qdrant: размерности совпадают со схемой коллекции,
повторная индексация идемпотентна, фильтр owner_id и job_id, recall@k на эталонном наборе
для четырёх стратегий (гибрид не хуже dense). Лексические fake-векторы не понимают смысла,
поэтому запросы с пометкой semantic здесь не считаются — их проверяет live-тест.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from golden import Golden, load_golden, mean, recall_at_k
from llm_service.main import create_app
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.server import ServiceState, build_server
from pydantic import SecretStr

pytestmark = pytest.mark.integration
TOKEN = "llm-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DENSE, COLBERT = 256, 64
K = 5


def run(owner: str = "alice", step: str = "index") -> dict[str, Any]:
    return {"run_id": f"run-{owner}", "owner_id": owner, "budget_usd": "0.20", "step": step}


@pytest.fixture
async def mcp_state(qdrant: Any) -> AsyncIterator[ServiceState]:
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"golden_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    await ensure_collection(client, spec)
    yield ServiceState(qdrant=client, collection=spec.name, spec=spec)
    await client.delete_collection(spec.name)
    await client.close()


def make_client_for(state: ServiceState, dense_dim: int = DENSE) -> httpx.AsyncClient:
    """ASGI-транспорт в том же цикле событий, что и gRPC-клиент Qdrant (TestClient — в другом)."""
    settings = Settings(
        llm_service_token=SecretStr(TOKEN),
        llm_provider_mode="fake",
        dense_dim=dense_dim,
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
    app = create_app(settings, run_startup=False, service=service)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://llm")


@pytest.fixture
async def llm(mcp_state: ServiceState) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client_for(mcp_state) as client:
        yield client


async def index_golden(
    client: httpx.AsyncClient, golden: Golden, job: str, owner: str = "alice"
) -> int:
    chunks = [
        {"chunk_id": cid, "job_id": job, "document_id": "report", "ordinal": n, "text": text}
        for n, (cid, text) in enumerate(golden.chunks.items())
    ]
    response = await client.post(
        "/v1/index", json={"chunks": chunks, "run": run(owner)}, headers=AUTH
    )
    assert response.status_code == 200, response.text
    return int(response.json()["indexed"])


async def search(
    client: httpx.AsyncClient, text: str, job: str, strategy: str, owner: str = "alice"
) -> list[str]:
    body = {
        "query": text,
        "job_id": job,
        "strategy": strategy,
        "top_k": 10,
        "run": run(owner, "search"),
    }
    response = await client.post("/v1/search", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    return [hit["chunk_id"] for hit in response.json()["results"]]


async def test_index_is_idempotent(llm: httpx.AsyncClient, mcp_state: ServiceState) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    assert await index_golden(llm, golden, job) == len(golden.chunks)
    assert await index_golden(llm, golden, job) == len(golden.chunks)
    count = await mcp_state.qdrant.count(mcp_state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == len(golden.chunks)


async def test_recall_on_golden_set(llm: httpx.AsyncClient) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(llm, golden, job)
    lexical = [q for q in golden.queries if not q.semantic]
    recall: dict[str, float] = {}
    for strategy in ("dense", "sparse", "hybrid", "hybrid_colbert"):
        scores = [
            recall_at_k(await search(llm, q.text, job, strategy), q.relevant, K) for q in lexical
        ]
        recall[strategy] = mean(scores)
    print(f"\nrecall@{K} (fake-кодировщики, {len(lexical)} запросов): {recall}")
    assert recall["sparse"] >= 0.9
    assert recall["hybrid"] >= recall["dense"]
    assert recall["hybrid_colbert"] >= recall["dense"]
    assert recall["hybrid_colbert"] >= 0.9


async def test_morphology_is_handled_by_sparse(llm: httpx.AsyncClient) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(llm, golden, job)
    # «выручки» в запросе, «Выручка» в чанке c01; «удовлетворенность» без «ё»
    by_name = {name: cid for cid, name in golden.names.items()}
    assert (await search(llm, "динамика выручки", job, "sparse"))[0] == by_name["c01"]
    assert (await search(llm, "удовлетворенностью клиентов", job, "sparse"))[0] == by_name["c17"]


async def test_owner_and_job_isolation(llm: httpx.AsyncClient) -> None:
    golden = load_golden()
    job_a, job_b = str(uuid.uuid4()), str(uuid.uuid4())
    await index_golden(llm, golden, job_a, owner="alice")
    assert await search(llm, "выручка компании", job_a, "hybrid_colbert", owner="bob") == []
    assert await search(llm, "выручка компании", job_b, "hybrid_colbert", owner="alice") == []
    assert await search(llm, "выручка компании", job_a, "hybrid_colbert", owner="alice")


async def test_stopword_only_query_returns_nothing(llm: httpx.AsyncClient) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(llm, golden, job)
    assert await search(llm, "и в на", job, "sparse") == []


async def test_dimension_mismatch_is_reported(mcp_state: ServiceState) -> None:
    """llm с DENSE_DIM, не совпадающим с коллекцией: mcp отказывает, точки не пишутся."""
    async with make_client_for(mcp_state, dense_dim=DENSE + 1) as client:
        chunk = {
            "chunk_id": str(uuid.uuid4()),
            "job_id": "j",
            "document_id": "d",
            "ordinal": 0,
            "text": "выручка",
        }
        response = await client.post(
            "/v1/index", json={"chunks": [chunk], "run": run()}, headers=AUTH
        )
    assert response.status_code == 502
    assert "размерность" in response.json()["message"]
