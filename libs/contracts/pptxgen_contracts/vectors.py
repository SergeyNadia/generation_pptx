"""Контракт векторного хранилища: models считает векторы, llm передаёт их Retriever в mcp,
mcp пишет точки в Qdrant.

Чанк — одна точка Qdrant с тремя именованными векторами (раздел 3.8).
Размерности dense и ColBERT задаются в .env и должны совпадать у models и mcp.

Передача матриц models → llm → mcp: ColBERT даёт вектор на каждый токен — 400 токенов × 128 чисел
в JSON занимают около 0,5 МБ на чанк. Поэтому матрицы идут бинарно: float16, little-endian,
base64 (≈ 136 КБ на такой чанк).
"""

import base64
import struct
from typing import Any, Literal

CHUNKS_COLLECTION = "chunks"

DENSE_VECTOR = "dense"  # модель эмбеддингов, косинус
SPARSE_VECTOR = "sparse"  # BM25 с русским стеммингом, модификатор IDF
COLBERT_VECTOR = "colbert"  # мультивектор (вектор на токен), MaxSim; только переранжирование

PAYLOAD_FIELDS = (
    "owner_id", "job_id", "document_id", "chunk_id", "ordinal", "tokens",
    "text", "source", "headings", "pages", "element_type", "language",
)  # fmt: skip
INDEXED_PAYLOAD_FIELDS = ("owner_id", "job_id", "document_id")
TENANT_FIELD = "owner_id"

# Стратегии поиска: основная — hybrid_colbert; остальные нужны для сравнения на эталонном наборе.
Strategy = Literal["hybrid_colbert", "hybrid", "dense", "sparse"]
STRATEGIES: tuple[str, ...] = ("hybrid_colbert", "hybrid", "dense", "sparse")


def encode_matrix(rows: list[list[float]]) -> dict[str, Any]:
    if not rows:
        raise ValueError("пустая матрица")
    width = len(rows[0])
    if any(len(row) != width for row in rows):
        raise ValueError("строки матрицы разной длины")
    flat = [value for row in rows for value in row]
    packed = struct.pack(f"<{len(flat)}e", *flat)
    return {
        "dtype": "float16",
        "shape": [len(rows), width],
        "b64": base64.b64encode(packed).decode(),
    }


def decode_matrix(data: dict[str, Any] | list[list[float]]) -> list[list[float]]:
    """Принимает закодированную матрицу или обычный список списков (для отладки)."""
    if isinstance(data, list):
        return [[float(v) for v in row] for row in data]
    if data.get("dtype") != "float16":
        raise ValueError("поддерживается только float16")
    count, width = (int(x) for x in data["shape"])
    raw = base64.b64decode(data["b64"], validate=True)
    if len(raw) != count * width * 2:
        raise ValueError("размер данных не совпадает с shape")
    flat = struct.unpack(f"<{count * width}e", raw)
    return [list(flat[i * width : (i + 1) * width]) for i in range(count)]
