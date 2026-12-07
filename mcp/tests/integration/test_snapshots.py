"""Этап 12, интеграция: резервная копия коллекции Qdrant и восстановление из неё."""

import io
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.snapshots import SnapshotClient
from pptxgen_contracts.vectors import COLBERT_VECTOR, DENSE_VECTOR, SPARSE_VECTOR
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

pytestmark = pytest.mark.integration


@pytest.fixture
async def client(qdrant: Any) -> AsyncIterator[AsyncQdrantClient]:
    qclient = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False)
    yield qclient
    await qclient.close()


def point(i: int, owner: str) -> qm.PointStruct:
    return qm.PointStruct(
        id=str(uuid.uuid4()),
        vector={
            DENSE_VECTOR: [float(i + 1)] * 8,
            SPARSE_VECTOR: qm.SparseVector(indices=[i + 1], values=[1.0]),
            COLBERT_VECTOR: [[float(i + 1)] * 4],
        },
        payload={"owner_id": owner, "job_id": "j", "document_id": "d", "n": i},
    )


async def test_backup_and_restore_roundtrip(client: AsyncQdrantClient, qdrant: Any) -> None:
    spec = CollectionSpec(f"backup_{uuid.uuid4().hex[:10]}", 8, 4)
    await ensure_collection(client, spec)
    try:
        await client.upsert(spec.name, [point(i, "alice") for i in range(5)], wait=True)
        snapshot = io.BytesIO()
        with SnapshotClient(qdrant.url, qdrant.api_key, spec.name) as snaps:
            size = snaps.backup(snapshot)
            assert size > 0
            assert size == len(snapshot.getvalue())
            # снимок не остаётся в хранилище Qdrant
            assert (await client.list_snapshots(spec.name)) == []

            # «авария»: часть точек удалена, лишняя добавлена
            await client.delete(
                spec.name,
                qm.FilterSelector(
                    filter=qm.Filter(must=[qm.FieldCondition(key="n", range=qm.Range(gte=2))])
                ),
                wait=True,
            )
            await client.upsert(spec.name, [point(99, "mallory")], wait=True)
            assert snaps.count() == 3

            snapshot.seek(0)
            snaps.restore(snapshot)
            assert snaps.count() == 5
        records, _ = await client.scroll(spec.name, limit=10, with_payload=True)
        assert sorted(r.payload["n"] for r in records if r.payload) == [0, 1, 2, 3, 4]
        info = await client.get_collection(spec.name)
        assert info.payload_schema  # индексы на месте
        assert "owner_id" in info.payload_schema
    finally:
        await client.delete_collection(spec.name)


def test_wrong_api_key_fails(qdrant: Any) -> None:
    import httpx

    with (
        SnapshotClient(qdrant.url, "wrong-key", "chunks") as snaps,
        pytest.raises(httpx.HTTPStatusError),
    ):
        snaps.create()
