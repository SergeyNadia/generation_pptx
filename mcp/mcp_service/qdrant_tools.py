"""index_chunks и search_chunks: запись и гибридный поиск в Qdrant (схемы 3.2a, 3.2c).

Фильтр по owner_id и job_id строит сам инструмент: owner_id приходит из JWT llm, а не из
аргументов. Текст чанка и его метаданные хранятся в payload точки: поиск сразу возвращает
текст, отдельная таблица чанков не нужна.
Основной поиск (hybrid_colbert) — один запрос Query API: dense top-K и sparse top-K → RRF →
ColBERT MaxSim → top_k. Остальные стратегии нужны для сравнения на эталонном наборе.
ColBERT-матрица приходит как float16 base64 (pptxgen_contracts.vectors.encode_matrix).
"""

import uuid
from typing import Any

from pptxgen_contracts.vectors import (
    COLBERT_VECTOR,
    DENSE_VECTOR,
    SPARSE_VECTOR,
    STRATEGIES,
    decode_matrix,
)
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

from mcp_service.qdrant_store import CollectionSpec

MAX_POINTS = 500
HIT_FIELDS = ["chunk_id", "document_id", "text", "source", "headings", "pages", "tokens"]


class VectorError(ValueError):
    pass


def _check_dense(vector: list[float], dim: int, name: str) -> None:
    if len(vector) != dim:
        raise VectorError(f"{name}: размерность {len(vector)}, ожидалась {dim}")


def _colbert(data: Any, dim: int) -> list[list[float]]:
    try:
        matrix = decode_matrix(data)
    except (ValueError, KeyError, TypeError) as error:
        raise VectorError(f"colbert: {error}") from error
    if not matrix:
        raise VectorError("colbert: пустой мультивектор")
    for row in matrix:
        _check_dense(row, dim, "colbert")
    return matrix


def _sparse(data: dict[str, Any]) -> qm.SparseVector:
    indices, values = list(data.get("indices", [])), list(data.get("values", []))
    if len(indices) != len(values):
        raise VectorError("sparse: indices и values разной длины")
    return qm.SparseVector(indices=indices, values=values)


def owner_filter(owner_id: str, job_id: str | None) -> qm.Filter:
    must: list[qm.Condition] = [
        qm.FieldCondition(key="owner_id", match=qm.MatchValue(value=owner_id))
    ]
    if job_id:
        must.append(qm.FieldCondition(key="job_id", match=qm.MatchValue(value=job_id)))
    return qm.Filter(must=must)


async def index_chunks(
    client: AsyncQdrantClient, spec: CollectionSpec, owner_id: str, points: list[dict[str, Any]]
) -> dict[str, Any]:
    if not owner_id:
        raise VectorError("нет owner_id")
    if not points or len(points) > MAX_POINTS:
        raise VectorError(f"нужно от 1 до {MAX_POINTS} точек")
    structs = []
    for point in points:
        chunk_id = str(uuid.UUID(str(point["chunk_id"])))
        _check_dense(point["dense"], spec.dense_dim, "dense")
        colbert = _colbert(point["colbert"], spec.colbert_dim)
        payload = {
            "owner_id": owner_id,  # из контекста, а не из точки
            "job_id": str(point["job_id"]),
            "document_id": str(point["document_id"]),
            "chunk_id": chunk_id,
            "ordinal": int(point.get("ordinal", 0)),
            "tokens": int(point.get("tokens", 0)),
            "text": str(point.get("text", "")),
            "source": str(point.get("source", "")),
            "headings": [str(h) for h in point.get("headings", [])],
            "pages": [int(n) for n in point.get("pages", [])],
            "element_type": str(point.get("element_type", "text")),
            "language": point.get("language"),
        }
        structs.append(
            qm.PointStruct(
                id=chunk_id,
                vector={
                    DENSE_VECTOR: point["dense"],
                    SPARSE_VECTOR: _sparse(point["sparse"]),
                    COLBERT_VECTOR: colbert,
                },
                payload=payload,
            )
        )
    await client.upsert(spec.name, points=structs, wait=True)  # id = chunk_id: повтор идемпотентен
    return {"upserted": len(structs)}


async def search_chunks(
    client: AsyncQdrantClient,
    spec: CollectionSpec,
    owner_id: str,
    job_id: str,
    dense: list[float] | None = None,
    sparse: dict[str, Any] | None = None,
    colbert: Any = None,
    top_k: int = 20,
    prefetch_k: int = 50,
    strategy: str = "hybrid_colbert",
) -> dict[str, Any]:
    if not owner_id or not job_id:
        raise VectorError("поиск только в пределах owner_id и job_id")
    if strategy not in STRATEGIES:
        raise VectorError(f"неизвестная стратегия {strategy!r}")
    limit = max(1, min(top_k, 100))
    prefetch_k = max(limit, min(prefetch_k, 500))
    scope = owner_filter(owner_id, job_id)

    branches: list[qm.Prefetch] = []
    if strategy != "sparse":
        if dense is None:
            raise VectorError(f"{strategy}: нужен dense-вектор запроса")
        _check_dense(dense, spec.dense_dim, "dense")
        branches.append(
            qm.Prefetch(query=dense, using=DENSE_VECTOR, limit=prefetch_k, filter=scope)
        )
    if strategy != "dense":
        if sparse is None:
            raise VectorError(f"{strategy}: нужен sparse-вектор запроса")
        query_sparse = _sparse(sparse)
        if query_sparse.indices:  # запрос из одних стоп-слов: ветку sparse пропускаем
            branches.append(
                qm.Prefetch(query=query_sparse, using=SPARSE_VECTOR, limit=prefetch_k, filter=scope)
            )
    if not branches:
        return {"results": []}

    if strategy in ("dense", "sparse"):
        [branch] = branches
        result = await client.query_points(
            spec.name,
            query=branch.query,
            using=branch.using,
            query_filter=scope,
            limit=limit,
            with_payload=HIT_FIELDS,
        )
    elif strategy == "hybrid":
        result = await client.query_points(
            spec.name,
            prefetch=branches,
            query=qm.FusionQuery(fusion=qm.Fusion.RRF),
            query_filter=scope,
            limit=limit,
            with_payload=HIT_FIELDS,
        )
    else:
        matrix = _colbert(colbert, spec.colbert_dim)
        result = await client.query_points(
            spec.name,
            prefetch=[
                qm.Prefetch(
                    prefetch=branches,
                    query=qm.FusionQuery(fusion=qm.Fusion.RRF),
                    limit=prefetch_k,
                )
            ],
            query=matrix,
            using=COLBERT_VECTOR,
            query_filter=scope,
            limit=limit,
            with_payload=HIT_FIELDS,
        )
    return {"results": [_hit(p) for p in result.points]}


def _hit(point: Any) -> dict[str, Any]:
    payload = point.payload or {}
    return {
        "chunk_id": str(payload.get("chunk_id") or point.id),
        "score": point.score,
        "document_id": str(payload.get("document_id", "")),
        "text": str(payload.get("text", "")),
        "source": str(payload.get("source", "")),
        "headings": list(payload.get("headings", [])),
        "pages": list(payload.get("pages", [])),
        "tokens": int(payload.get("tokens", 0)),
    }


async def delete_chunks(
    client: AsyncQdrantClient,
    spec: CollectionSpec,
    owner_id: str,
    job_id: str,
    document_ids: list[str],
    keep_ids: list[str],
) -> dict[str, Any]:
    """Удаляет точки документов задачи, кроме keep_ids: после переиндексации старых нет."""
    if not owner_id or not job_id or not document_ids:
        raise VectorError("удаление только в пределах owner_id, job_id и документов")
    if len(keep_ids) > 50_000:
        raise VectorError("слишком много keep_ids")
    keep: list[qm.ExtendedPointId] = [str(uuid.UUID(str(k))) for k in keep_ids]
    scope = owner_filter(owner_id, job_id)
    must = list(scope.must or [])
    must.append(
        qm.FieldCondition(key="document_id", match=qm.MatchAny(any=[str(d) for d in document_ids]))
    )
    stale = qm.Filter(must=must, must_not=[qm.HasIdCondition(has_id=keep)] if keep else None)
    count = await client.count(spec.name, count_filter=stale, exact=True)
    if count.count:
        await client.delete(spec.name, points_selector=qm.FilterSelector(filter=stale), wait=True)
    return {"deleted": count.count}
