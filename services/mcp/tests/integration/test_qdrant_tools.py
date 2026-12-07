"""Операции Qdrant ретривера mcp на настоящем Qdrant (наружу они не торчат: только через
инструменты index_chunks и retrieve, где owner_id берётся из JWT).

search_chunks не отдаёт чужие owner_id и точки других задач; повторная запись идемпотентна;
ColBERT-матрица принимается и списком, и в float16 base64; четыре стратегии поиска.
"""

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.qdrant_tools import delete_chunks, index_chunks, search_chunks
from mcp_service.server import EXPECTED_ERRORS, ServiceState
from pptxgen_contracts.vectors import encode_matrix

pytestmark = pytest.mark.integration
DENSE, COLBERT = 8, 4


def point(seed: int, job: str, doc: str = "d1") -> dict[str, Any]:
    dense = [((seed * 3 + i) % 7 + 1) / 7 for i in range(DENSE)]
    colbert = [[((seed + i + k) % 5 + 1) / 5 for i in range(COLBERT)] for k in range(3)]
    return {
        "chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job}-{seed}")),
        "job_id": job,
        "document_id": doc,
        "ordinal": seed,
        "tokens": 300,
        "dense": dense,
        "sparse": {"indices": [seed, 100 + seed], "values": [1.0, 0.5]},
        "colbert": colbert,
    }


@pytest.fixture
async def state(qdrant: Any) -> AsyncIterator[ServiceState]:
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"tools_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    await ensure_collection(client, spec)
    yield ServiceState(qdrant=client, collection=spec.name, spec=spec)
    await client.delete_collection(spec.name)
    await client.close()


OPERATIONS = {
    "index_chunks": index_chunks,
    "search_chunks": search_chunks,
    "delete_chunks": delete_chunks,
}


async def call(state: ServiceState, name: str, args: dict[str, Any]) -> Any:
    """Результат в форме ответа инструмента: structured_content или is_error с текстом."""
    try:
        result = await OPERATIONS[name](state.qdrant, state.spec, **args)  # type: ignore[operator]
    except EXPECTED_ERRORS as error:
        content = [SimpleNamespace(text=f"{type(error).__name__}: {error}")]
        return SimpleNamespace(structured_content=None, is_error=True, content=content)
    return SimpleNamespace(structured_content=result, is_error=False, content=[])


def query(job: str) -> dict[str, Any]:
    probe = point(1, job)
    return {
        "job_id": job,
        "dense": probe["dense"],
        "sparse": probe["sparse"],
        "colbert": probe["colbert"],
        "top_k": 10,
    }


async def test_owner_and_job_isolation(state: ServiceState) -> None:
    job_a, job_b = str(uuid.uuid4()), str(uuid.uuid4())
    alice = [point(n, job_a) for n in range(5)]
    await call(state, "index_chunks", {"owner_id": "alice", "points": alice})
    await call(state, "index_chunks", {"owner_id": "alice", "points": [point(9, job_b)]})
    # bob пытается положить точку с чужим job_id: owner_id в payload всё равно его собственный
    await call(state, "index_chunks", {"owner_id": "bob", "points": [point(20, job_a)]})

    found = (
        await call(state, "search_chunks", {"owner_id": "alice", **query(job_a)})
    ).structured_content
    ids = {r["chunk_id"] for r in found["results"]}
    assert ids == {p["chunk_id"] for p in alice}
    assert found["results"][0]["score"] >= found["results"][-1]["score"]

    bob = (
        await call(state, "search_chunks", {"owner_id": "bob", **query(job_a)})
    ).structured_content
    assert {r["chunk_id"] for r in bob["results"]} == {point(20, job_a)["chunk_id"]}


async def test_index_is_idempotent(state: ServiceState) -> None:
    job = str(uuid.uuid4())
    points = [point(n, job) for n in range(3)]
    for _ in range(2):
        result = await call(state, "index_chunks", {"owner_id": "alice", "points": points})
        assert result.structured_content == {"upserted": 3}
    count = await state.qdrant.count(state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == 3


@pytest.mark.parametrize(
    "broken",
    [
        {"dense": [0.1] * (DENSE + 1)},
        {"colbert": [[0.1] * (COLBERT - 1)]},
        {"colbert": []},
        {"colbert": {"dtype": "float16", "shape": [1, COLBERT], "b64": "AAAA"}},
        {"sparse": {"indices": [1, 2], "values": [1.0]}},
        {"chunk_id": "not-a-uuid"},
    ],
)
async def test_bad_vectors_rejected(state: ServiceState, broken: dict[str, Any]) -> None:
    bad = {**point(1, str(uuid.uuid4())), **broken}
    result = await call(state, "index_chunks", {"owner_id": "alice", "points": [bad]})
    assert result.is_error


async def test_search_requires_scope(state: ServiceState) -> None:
    result = await call(state, "search_chunks", {"owner_id": "", **query(str(uuid.uuid4()))})
    assert result.is_error


async def test_encoded_colbert_matrix_accepted(state: ServiceState) -> None:
    job = str(uuid.uuid4())
    points = [
        {**point(n, job), "colbert": encode_matrix(point(n, job)["colbert"])} for n in range(3)
    ]
    result = await call(state, "index_chunks", {"owner_id": "alice", "points": points})
    assert result.structured_content == {"upserted": 3}
    probe = query(job)
    probe["colbert"] = encode_matrix(probe["colbert"])
    found = (await call(state, "search_chunks", {"owner_id": "alice", **probe})).structured_content
    assert found["results"][0]["chunk_id"] == point(1, job)["chunk_id"]


@pytest.mark.parametrize(
    ("strategy", "drop"),
    [("hybrid", {"colbert"}), ("dense", {"sparse", "colbert"}), ("sparse", {"dense", "colbert"})],
)
async def test_strategies(state: ServiceState, strategy: str, drop: set[str]) -> None:
    job = str(uuid.uuid4())
    await call(
        state, "index_chunks", {"owner_id": "alice", "points": [point(n, job) for n in range(5)]}
    )
    probe = {k: v for k, v in query(job).items() if k not in drop}
    found = (
        await call(state, "search_chunks", {"owner_id": "alice", "strategy": strategy, **probe})
    ).structured_content
    assert found["results"], strategy
    assert found["results"][0]["chunk_id"] == point(1, job)["chunk_id"]


async def test_strategy_needs_its_vectors(state: ServiceState) -> None:
    job = str(uuid.uuid4())
    probe = {k: v for k, v in query(job).items() if k != "dense"}
    result = await call(
        state, "search_chunks", {"owner_id": "alice", "strategy": "hybrid", **probe}
    )
    assert result.is_error
    bad = await call(
        state, "search_chunks", {"owner_id": "alice", "strategy": "magic", **query(job)}
    )
    assert bad.is_error


async def test_empty_sparse_query_is_skipped(state: ServiceState) -> None:
    job = str(uuid.uuid4())
    await call(
        state, "index_chunks", {"owner_id": "alice", "points": [point(n, job) for n in range(3)]}
    )
    empty = {"indices": [], "values": []}
    only_sparse = {"job_id": job, "sparse": empty, "strategy": "sparse"}
    found = (
        await call(state, "search_chunks", {"owner_id": "alice", **only_sparse})
    ).structured_content
    assert found == {"results": []}
    hybrid = {**query(job), "sparse": empty}
    found = (await call(state, "search_chunks", {"owner_id": "alice", **hybrid})).structured_content
    assert found["results"][0]["chunk_id"] == point(1, job)["chunk_id"]


async def test_delete_chunks_keeps_listed_and_foreign(state: ServiceState) -> None:
    job, other_job = str(uuid.uuid4()), str(uuid.uuid4())
    mine = [point(n, job, doc="d1") for n in range(4)]
    await call(state, "index_chunks", {"owner_id": "alice", "points": mine})
    await call(state, "index_chunks", {"owner_id": "alice", "points": [point(7, job, doc="d2")]})
    await call(state, "index_chunks", {"owner_id": "alice", "points": [point(8, other_job, "d1")]})
    await call(state, "index_chunks", {"owner_id": "bob", "points": [point(9, job, doc="d1")]})
    keep = [mine[0]["chunk_id"], mine[1]["chunk_id"]]
    args = {"owner_id": "alice", "job_id": job, "document_ids": ["d1"], "keep_ids": keep}
    result = await call(state, "delete_chunks", args)
    assert result.structured_content == {"deleted": 2}
    count = await state.qdrant.count(state.collection, exact=True)  # type: ignore[union-attr]
    assert count.count == 2 + 1 + 1 + 1  # оставленные, d2, другая задача, чужой владелец


async def test_delete_chunks_requires_scope(state: ServiceState) -> None:
    args = {"owner_id": "alice", "job_id": "", "document_ids": ["d1"], "keep_ids": []}
    assert (await call(state, "delete_chunks", args)).is_error
    args = {"owner_id": "alice", "job_id": "j", "document_ids": [], "keep_ids": []}
    assert (await call(state, "delete_chunks", args)).is_error
