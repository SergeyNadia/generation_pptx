"""Ретривер mcp на настоящем Qdrant (замечание п. 8): векторы считает llm (fake-кодировщики,
по HTTP с JWT mcp), запись и поиск — в mcp.

Проверяется весь путь mcp → llm (/v1/encode) → Qdrant: размерности совпадают со схемой
коллекции, повторная индексация идемпотентна, фильтр owner_id и job_id, recall@k на эталонном
наборе для четырёх стратегий (гибрид не хуже dense), кэш поиска и его сброс при переиндексации.
Лексические fake-векторы не понимают смысла, поэтому запросы с пометкой semantic здесь не
считаются — их проверяет live-тест.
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
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_harness import call
from mcp_service.llm_client import LlmClient
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from pptxgen_contracts.cache import MemoryCache
from pptxgen_contracts.llm_api import IndexChunk, RunInfo
from pptxgen_contracts.testing import signer, trusted

pytestmark = pytest.mark.integration
DENSE, COLBERT = 256, 64
K = 5


def run(owner: str = "alice", step: str = "index") -> RunInfo:
    return RunInfo(run_id=f"run-{owner}", owner_id=owner, budget_usd="0.20", step=step)


def llm_client(dense_dim: int = DENSE) -> LlmClient:
    """llm в процессе по HTTP (ASGI) с настоящей проверкой JWT mcp."""
    settings = Settings(
        trusted_service_keys=trusted("mcp"),
        llm_provider_mode="fake",
        dense_dim=dense_dim,
        colbert_dim=COLBERT,
    )
    service = LlmService(
        settings, build_roles(settings), FakeProvider(), MemoryUsageStore(), MemoryTracer()
    )
    app = create_app(settings, run_startup=False, service=service)
    return LlmClient("http://llm", signer("mcp"), transport=httpx.ASGITransport(app=app))


@pytest.fixture
async def mcp_state(qdrant: Any) -> AsyncIterator[ServiceState]:
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"golden_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    await ensure_collection(client, spec)
    llm = llm_client()
    cache = MemoryCache("mcp:")
    state = ServiceState(qdrant=client, collection=spec.name, spec=spec, llm=llm, cache=cache)
    state.retriever = Retriever(llm, client, spec, cache, batch=8)
    yield state
    await client.delete_collection(spec.name)
    await client.close()
    await llm.aclose()


@pytest.fixture
def retriever(mcp_state: ServiceState) -> Retriever:
    assert mcp_state.retriever is not None
    return mcp_state.retriever


async def index_golden(retriever: Retriever, golden: Golden, job: str, owner: str = "alice") -> int:
    chunks = [
        IndexChunk(chunk_id=cid, job_id=job, document_id="report", ordinal=n, text=text)
        for n, (cid, text) in enumerate(golden.chunks.items())
    ]
    return (await retriever.index(run(owner), chunks)).indexed


async def search(
    retriever: Retriever, text: str, job: str, strategy: str, owner: str = "alice"
) -> list[str]:
    found = await retriever.retrieve(run(owner, "search"), text, job, top_k=10, strategy=strategy)
    return [hit.chunk_id for hit in found.results]


async def test_index_is_idempotent(retriever: Retriever, mcp_state: ServiceState) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    assert await index_golden(retriever, golden, job) == len(golden.chunks)
    assert await index_golden(retriever, golden, job) == len(golden.chunks)
    count = await mcp_state.qdrant.count(mcp_state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == len(golden.chunks)


async def test_recall_on_golden_set(retriever: Retriever) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(retriever, golden, job)
    lexical = [q for q in golden.queries if not q.semantic]
    recall: dict[str, float] = {}
    for strategy in ("dense", "sparse", "hybrid", "hybrid_colbert"):
        scores = [
            recall_at_k(await search(retriever, q.text, job, strategy), q.relevant, K)
            for q in lexical
        ]
        recall[strategy] = mean(scores)
    print(f"\nrecall@{K} (fake-кодировщики, {len(lexical)} запросов): {recall}")
    assert recall["sparse"] >= 0.9
    assert recall["hybrid"] >= recall["dense"]
    assert recall["hybrid_colbert"] >= recall["dense"]
    assert recall["hybrid_colbert"] >= 0.9


async def test_morphology_is_handled_by_sparse(retriever: Retriever) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(retriever, golden, job)
    # «выручки» в запросе, «Выручка» в чанке c01; «удовлетворенность» без «ё»
    by_name = {name: cid for cid, name in golden.names.items()}
    assert (await search(retriever, "динамика выручки", job, "sparse"))[0] == by_name["c01"]
    found = await search(retriever, "удовлетворенностью клиентов", job, "sparse")
    assert found[0] == by_name["c17"]


async def test_owner_and_job_isolation(retriever: Retriever) -> None:
    golden = load_golden()
    job_a, job_b = str(uuid.uuid4()), str(uuid.uuid4())
    await index_golden(retriever, golden, job_a, owner="alice")
    assert await search(retriever, "выручка компании", job_a, "hybrid_colbert", owner="bob") == []
    assert await search(retriever, "выручка компании", job_b, "hybrid_colbert") == []
    assert await search(retriever, "выручка компании", job_a, "hybrid_colbert")


async def test_stopword_only_query_returns_nothing(retriever: Retriever) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(retriever, golden, job)
    assert await search(retriever, "и в на", job, "sparse") == []


async def test_retrieve_cache_and_invalidation(retriever: Retriever) -> None:
    """Повторный запрос — из кэша; переиндексация задачи сбрасывает кэш (замечание п. 5)."""
    golden = load_golden()
    job = str(uuid.uuid4())
    await index_golden(retriever, golden, job)
    first = await retriever.retrieve(run(), "выручка компании", job, strategy="hybrid")
    second = await retriever.retrieve(run(), "выручка компании", job, strategy="hybrid")
    assert (first.cached, second.cached) == (False, True)
    assert second.results == first.results
    await index_golden(retriever, golden, job)
    third = await retriever.retrieve(run(), "выручка компании", job, strategy="hybrid")
    assert third.cached is False


async def test_replace_documents_removes_stale_points(
    retriever: Retriever, mcp_state: ServiceState
) -> None:
    job = str(uuid.uuid4())
    first = [
        IndexChunk(chunk_id=str(uuid.uuid4()), job_id=job, document_id="d", ordinal=n, text=t)
        for n, t in enumerate(["выручка выросла", "склад в Казани", "наставничество"])
    ]
    await retriever.index(run(), first)
    result = await retriever.index(run(), first[:1], replace_documents=True)
    assert (result.indexed, result.deleted) == (1, 2)
    count = await mcp_state.qdrant.count(mcp_state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == 1


async def test_tools_index_and_retrieve_through_mcp(mcp_state: ServiceState) -> None:
    """Полный путь как у backend: инструменты MCP по HTTP с JWT, owner_id — из токена."""
    job = str(uuid.uuid4())
    chunk = {
        "chunk_id": str(uuid.uuid4()),
        "job_id": job,
        "document_id": "d",
        "ordinal": 0,
        "text": "Выручка компании выросла на двенадцать процентов",
    }
    indexed = await call(mcp_state, "index_chunks", {"chunks": [chunk]}, owner="alice", job=job)
    assert not indexed.is_error, indexed.content
    query = {"query": "выручка", "job_id": job, "strategy": "hybrid_colbert"}
    found = await call(mcp_state, "retrieve", query, owner="alice", job=job)
    assert [h["chunk_id"] for h in found.structured_content["results"]] == [chunk["chunk_id"]]
    other = await call(mcp_state, "retrieve", query, owner="bob", job=job)
    assert other.structured_content["results"] == []


async def test_dimension_mismatch_is_reported(mcp_state: ServiceState) -> None:
    """llm с DENSE_DIM, не совпадающим с коллекцией: ретривер отказывает, точки не пишутся."""
    assert mcp_state.qdrant is not None
    assert mcp_state.spec is not None
    llm = llm_client(dense_dim=DENSE + 1)
    retriever = Retriever(llm, mcp_state.qdrant, mcp_state.spec)
    chunk = IndexChunk(chunk_id=str(uuid.uuid4()), job_id="j", document_id="d", ordinal=0, text="в")
    with pytest.raises(Exception, match="размерность"):
        await retriever.index(run(), [chunk])
    await llm.aclose()
