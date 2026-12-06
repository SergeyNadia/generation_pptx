"""Коллекция chunks в Qdrant: схема, создание при старте, сверка с ожидаемой.

Проверено на Qdrant 1.20.3 и qdrant-client 1.20: три именованных вектора в одной точке,
ColBERT как мультивектор MaxSim без HNSW-индекса (hnsw m=0, только переранжирование),
sparse с модификатором IDF, tenant-индекс по owner_id.
"""

import asyncio
import logging
import warnings
from dataclasses import dataclass

from pptxgen_contracts.vectors import (
    COLBERT_VECTOR,
    DENSE_VECTOR,
    INDEXED_PAYLOAD_FIELDS,
    SPARSE_VECTOR,
    TENANT_FIELD,
)
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

log = logging.getLogger("pptxgen.mcp.qdrant")


class SchemaMismatchError(RuntimeError):
    """Коллекция уже есть, но её схема не совпадает с ожидаемой."""


@dataclass(frozen=True)
class CollectionSpec:
    name: str
    dense_dim: int
    colbert_dim: int

    def vectors_config(self) -> dict[str, qm.VectorParams]:
        return {
            DENSE_VECTOR: qm.VectorParams(size=self.dense_dim, distance=qm.Distance.COSINE),
            COLBERT_VECTOR: qm.VectorParams(
                size=self.colbert_dim,
                distance=qm.Distance.COSINE,
                multivector_config=qm.MultiVectorConfig(
                    comparator=qm.MultiVectorComparator.MAX_SIM
                ),
                hnsw_config=qm.HnswConfigDiff(m=0),
            ),
        }

    def sparse_vectors_config(self) -> dict[str, qm.SparseVectorParams]:
        return {SPARSE_VECTOR: qm.SparseVectorParams(modifier=qm.Modifier.IDF)}


def make_client(url: str, api_key: str, grpc_port: int, prefer_grpc: bool) -> AsyncQdrantClient:
    # Ключ по HTTP без TLS — норма внутри сети vectors (internal, только mcp и qdrant):
    # предупреждение клиента об этом гасим, чтобы не засорять логи.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        return AsyncQdrantClient(
            url=url,
            api_key=api_key or None,
            grpc_port=grpc_port,
            prefer_grpc=prefer_grpc,
            timeout=10,
        )


def schema_problems(info: qm.CollectionInfo, spec: CollectionSpec) -> list[str]:
    params = info.config.params
    vectors = params.vectors if isinstance(params.vectors, dict) else {}
    problems: list[str] = []

    dense = vectors.get(DENSE_VECTOR)
    if dense is None:
        problems.append("нет вектора dense")
    else:
        if dense.size != spec.dense_dim:
            problems.append(f"dense: размерность {dense.size}, ожидалась {spec.dense_dim}")
        if dense.distance != qm.Distance.COSINE:
            problems.append(f"dense: метрика {dense.distance}, ожидался косинус")
        if dense.multivector_config is not None:
            problems.append("dense: не должен быть мультивектором")

    colbert = vectors.get(COLBERT_VECTOR)
    if colbert is None:
        problems.append("нет вектора colbert")
    else:
        if colbert.size != spec.colbert_dim:
            problems.append(f"colbert: размерность {colbert.size}, ожидалась {spec.colbert_dim}")
        comparator = colbert.multivector_config.comparator if colbert.multivector_config else None
        if comparator != qm.MultiVectorComparator.MAX_SIM:
            problems.append("colbert: нужен мультивектор с MaxSim")
        if colbert.hnsw_config is None or colbert.hnsw_config.m != 0:
            problems.append("colbert: HNSW-индекс должен быть отключён (m=0)")

    sparse = (params.sparse_vectors or {}).get(SPARSE_VECTOR)
    if sparse is None:
        problems.append("нет вектора sparse")
    elif sparse.modifier != qm.Modifier.IDF:
        problems.append("sparse: нужен модификатор IDF")
    return problems


async def ensure_collection(client: AsyncQdrantClient, spec: CollectionSpec) -> None:
    """Создаёт коллекцию и payload-индексы, если их нет; падает при расхождении схемы."""
    if not await client.collection_exists(spec.name):
        log.info("создаю коллекцию %s", spec.name)
        await client.create_collection(
            spec.name,
            vectors_config=spec.vectors_config(),
            sparse_vectors_config=spec.sparse_vectors_config(),
        )
    info = await client.get_collection(spec.name)
    problems = schema_problems(info, spec)
    if problems:
        raise SchemaMismatchError(f"коллекция {spec.name}: " + "; ".join(problems))
    existing = set(info.payload_schema or {})
    for field in INDEXED_PAYLOAD_FIELDS:
        if field in existing:
            continue
        await client.create_payload_index(
            spec.name,
            field_name=field,
            field_schema=qm.KeywordIndexParams(
                type=qm.KeywordIndexType.KEYWORD, is_tenant=field == TENANT_FIELD
            ),
            wait=True,
        )


async def ensure_collection_with_retry(
    client: AsyncQdrantClient, spec: CollectionSpec, attempts: int = 30, delay_s: float = 2.0
) -> None:
    for attempt in range(1, attempts + 1):
        try:
            await ensure_collection(client, spec)
            return
        except SchemaMismatchError:
            raise
        except Exception as error:
            if attempt == attempts:
                raise
            log.warning("qdrant: попытка %s не удалась (%s)", attempt, type(error).__name__)
            await asyncio.sleep(delay_s)
