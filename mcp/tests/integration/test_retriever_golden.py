"""Retriever mcp на настоящем Qdrant (схемы 3.2a и 3.2c): векторы считает models (fake-
кодировщики), запись и поиск — Retriever в mcp; текст чанка хранится в payload точки.

Проверяется путь models (/v1/encode) → llm → mcp (index_chunks, search_chunks) → Qdrant:
размерности совпадают со схемой коллекции, повторная индексация идемпотентна, фильтр owner_id
и job_id, recall@k на эталонном наборе для четырёх стратегий (гибрид не хуже dense), кэш поиска
и его сброс при переиндексации. Лексические fake-векторы не понимают смысла, поэтому запросы с
пометкой semantic здесь не считаются — их проверяет live-тест.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from golden import Golden, load_golden, mean, recall_at_k
from mcp_harness import call
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from pptxgen_contracts.cache import MemoryCache
from vector_points import models, points, query

pytestmark = pytest.mark.integration
DENSE, COLBERT = 256, 64
K = 5


@pytest.fixture
async def mcp_state(qdrant: Any) -> AsyncIterator[ServiceState]:
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"golden_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    await ensure_collection(client, spec)
    cache = MemoryCache("mcp:")
    state = ServiceState(qdrant=client, collection=spec.name, spec=spec, cache=cache)
    state.retriever = Retriever(client, spec, cache)
    yield state
    await client.delete_collection(spec.name)
    await client.close()


@pytest.fixture
def retriever(mcp_state: ServiceState) -> Retriever:
    assert mcp_state.retriever is not None
    return mcp_state.retriever


SERVICE = models(DENSE, COLBERT)


async def index_golden(retriever: Retriever, golden: Golden, job: str, owner: str = "alice") -> int:
    return (await retriever.index(owner, await points(SERVICE, golden.chunks, job))).indexed


async def search(
    retriever: Retriever, text: str, job: str, strategy: str, owner: str = "alice"
) -> list[str]:
    vectors = await query(SERVICE, text, strategy)
    found = await retriever.search(owner, job, vectors, top_k=10, strategy=strategy)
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
    vectors = await query(SERVICE, "выручка компании", "hybrid")
    first = await retriever.search("alice", job, vectors, strategy="hybrid")
    second = await retriever.search("alice", job, vectors, strategy="hybrid")
    assert (first.cached, second.cached) == (False, True)
    assert second.results == first.results
    assert first.results[0].text  # текст чанка — из payload точки
    await index_golden(retriever, golden, job)
    third = await retriever.search("alice", job, vectors, strategy="hybrid")
    assert third.cached is False


async def test_replace_documents_removes_stale_points(
    retriever: Retriever, mcp_state: ServiceState
) -> None:
    job = str(uuid.uuid4())
    texts = {str(uuid.uuid4()): t for t in ["выручка выросла", "склад в Казани", "наставничество"]}
    first = await points(SERVICE, texts, job, "d")
    await retriever.index("alice", first)
    result = await retriever.index("alice", first[:1], replace_documents=True)
    assert (result.indexed, result.deleted) == (1, 2)
    count = await mcp_state.qdrant.count(mcp_state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == 1


async def test_tools_index_and_search_through_mcp(mcp_state: ServiceState) -> None:
    """Полный путь как у llm: инструменты MCP по HTTP с JWT, owner_id — из токена."""
    job = str(uuid.uuid4())
    chunk_id = str(uuid.uuid4())
    text = "Выручка компании выросла на двенадцать процентов"
    [point] = await points(SERVICE, {chunk_id: text}, job, "d")
    arguments = {"points": [point.model_dump(mode="json")], "replace_documents": True}
    indexed = await call(mcp_state, "index_chunks", arguments, owner="alice", job=job)
    assert not indexed.is_error, indexed.content
    vectors = (await query(SERVICE, "выручка", "hybrid_colbert")).model_dump(mode="json")
    request = {"job_id": job, "vectors": vectors, "strategy": "hybrid_colbert"}
    found = await call(mcp_state, "search_chunks", request, owner="alice", job=job)
    [hit] = found.structured_content["results"]
    assert (hit["chunk_id"], hit["text"], hit["source"]) == (chunk_id, text, "report.pdf")
    other = await call(mcp_state, "search_chunks", request, owner="bob", job=job)
    assert other.structured_content["results"] == []


async def test_dimension_mismatch_is_reported(mcp_state: ServiceState) -> None:
    """models с DENSE_DIM, не совпадающим с коллекцией: Retriever отказывает, точки не пишутся."""
    assert mcp_state.retriever is not None
    wrong = await points(models(DENSE + 1, COLBERT), {str(uuid.uuid4()): "в"}, "j", "d")
    with pytest.raises(Exception, match="размерность"):
        await mcp_state.retriever.index("alice", wrong)
