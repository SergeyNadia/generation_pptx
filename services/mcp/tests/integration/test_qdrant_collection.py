"""Этап 1, интеграция: коллекция chunks в настоящем Qdrant.

Заодно проверяет пункты [Проверить] из раздела 11.2 на выбранной версии Qdrant:
вложенный prefetch, мультивектор без индекса, sparse с IDF, фильтр по owner_id и job_id.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from mcp_service.qdrant_store import (
    CollectionSpec,
    SchemaMismatchError,
    ensure_collection,
    make_client,
    schema_problems,
)
from mcp_service.server import create_app
from mcp_service.settings import Settings
from pptxgen_contracts.testing import private_key
from pptxgen_contracts.vectors import COLBERT_VECTOR, DENSE_VECTOR, SPARSE_VECTOR
from pydantic import SecretStr
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm
from starlette.testclient import TestClient

pytestmark = pytest.mark.integration

DENSE_DIM, COLBERT_DIM = 8, 4


@pytest.fixture
async def client(qdrant: Any) -> AsyncIterator[AsyncQdrantClient]:
    qclient = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    yield qclient
    await qclient.close()


@pytest.fixture
async def spec(client: AsyncQdrantClient) -> AsyncIterator[CollectionSpec]:
    collection = CollectionSpec(f"test_{uuid.uuid4().hex[:10]}", DENSE_DIM, COLBERT_DIM)
    yield collection
    await client.delete_collection(collection.name)


async def test_ensure_collection_creates_expected_schema(
    client: AsyncQdrantClient, spec: CollectionSpec
) -> None:
    await ensure_collection(client, spec)
    await ensure_collection(client, spec)  # повторный старт ничего не ломает
    info = await client.get_collection(spec.name)
    assert schema_problems(info, spec) == []
    payload = info.payload_schema or {}
    assert {"owner_id", "job_id", "document_id"} <= set(payload)


async def test_schema_mismatch_is_detected(client: AsyncQdrantClient, spec: CollectionSpec) -> None:
    await ensure_collection(client, spec)
    wrong = CollectionSpec(spec.name, dense_dim=DENSE_DIM * 2, colbert_dim=COLBERT_DIM)
    with pytest.raises(SchemaMismatchError, match="dense: размерность"):
        await ensure_collection(client, wrong)


def _vec(seed: int, dim: int) -> list[float]:
    return [((seed * 7 + i * 3) % 11) / 10 + 0.05 for i in range(dim)]


async def test_hybrid_query_with_nested_prefetch_and_owner_filter(
    client: AsyncQdrantClient, spec: CollectionSpec
) -> None:
    await ensure_collection(client, spec)
    job = str(uuid.uuid4())
    points = []
    for n, owner in enumerate(["alice", "alice", "bob"]):
        points.append(
            qm.PointStruct(
                id=str(uuid.uuid4()),
                vector={
                    DENSE_VECTOR: _vec(n, DENSE_DIM),
                    SPARSE_VECTOR: qm.SparseVector(indices=[1, 5 + n], values=[0.5, 1.0]),
                    COLBERT_VECTOR: [_vec(n + k, COLBERT_DIM) for k in range(3)],
                },
                payload={"owner_id": owner, "job_id": job, "ordinal": n},
            )
        )
    await client.upsert(spec.name, points=points, wait=True)

    owner_filter = qm.Filter(
        must=[
            qm.FieldCondition(key="owner_id", match=qm.MatchValue(value="alice")),
            qm.FieldCondition(key="job_id", match=qm.MatchValue(value=job)),
        ]
    )
    result = await client.query_points(
        spec.name,
        prefetch=[
            qm.Prefetch(
                prefetch=[
                    qm.Prefetch(
                        query=_vec(0, DENSE_DIM), using=DENSE_VECTOR, limit=50, filter=owner_filter
                    ),
                    qm.Prefetch(
                        query=qm.SparseVector(indices=[1, 5], values=[1.0, 1.0]),
                        using=SPARSE_VECTOR,
                        limit=50,
                        filter=owner_filter,
                    ),
                ],
                query=qm.FusionQuery(fusion=qm.Fusion.RRF),
                limit=50,
            )
        ],
        query=[_vec(k, COLBERT_DIM) for k in range(2)],
        using=COLBERT_VECTOR,
        limit=20,
        with_payload=True,
    )
    owners = {p.payload["owner_id"] for p in result.points if p.payload}
    assert owners == {"alice"}, "чужие точки не должны попадать в выдачу"
    assert len(result.points) == 2


async def test_api_key_is_required(qdrant: Any) -> None:
    anonymous = AsyncQdrantClient(url=qdrant.url, prefer_grpc=False, timeout=5)
    try:
        with pytest.raises(Exception, match=r"401|nauthorized|API key"):
            await anonymous.get_collections()
    finally:
        await anonymous.close()


@pytest.mark.parametrize(
    ("mode", "status", "checks"),
    [
        ("signature", 200, {"qdrant": "ok"}),
        # ClamAV включён, а демона нет: mcp честно нездоров (fail closed).
        ("clamav", 503, {"qdrant": "ok", "clamd": "fail: нет ответа"}),
    ],
)
def test_mcp_startup_creates_collection_and_reports_health(
    qdrant: Any, mode: str, status: int, checks: dict[str, str]
) -> None:
    name = f"startup_{uuid.uuid4().hex[:10]}"
    settings = Settings(
        mcp_allowed_hosts="testserver",
        service_jwt_private_key=SecretStr(private_key("mcp")),
        qdrant_url=qdrant.url,
        qdrant_api_key=SecretStr(qdrant.api_key),
        qdrant_collection=name,
        dense_dim=DENSE_DIM,
        colbert_dim=COLBERT_DIM,
        antivirus_mode=mode,
        clamd_address="/nonexistent/clamd.sock",
    )
    with TestClient(create_app(settings)) as test_client:
        response = test_client.get("/health")
    assert response.status_code == status, response.text
    assert response.json()["checks"] == checks
