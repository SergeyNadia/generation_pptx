"""Эталонный набор поиска (fixtures/golden_search.json) и метрика recall@k."""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden_search.json"
NAMESPACE = uuid.UUID("6f1f7a52-2f4e-4d43-9a39-6c1f3f9f0a55")


@dataclass(frozen=True)
class GoldenQuery:
    id: str
    text: str
    relevant: frozenset[str]  # chunk_id (uuid)
    semantic: bool


@dataclass(frozen=True)
class Golden:
    chunks: dict[str, str]  # chunk_id (uuid) → текст
    names: dict[str, str]  # chunk_id → короткое имя c01…
    queries: list[GoldenQuery]


def chunk_uuid(name: str) -> str:
    return str(uuid.uuid5(NAMESPACE, name))


def load_golden() -> Golden:
    data: dict[str, Any] = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    chunks = {chunk_uuid(name): text for name, text in data["chunks"].items()}
    names = {chunk_uuid(name): name for name in data["chunks"]}
    queries = [
        GoldenQuery(
            q["id"],
            q["text"],
            frozenset(chunk_uuid(n) for n in q["relevant"]),
            bool(q.get("semantic", False)),
        )
        for q in data["queries"]
    ]
    return Golden(chunks, names, queries)


def recall_at_k(found: list[str], relevant: frozenset[str], k: int) -> float:
    return len(set(found[:k]) & relevant) / len(relevant)


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0
