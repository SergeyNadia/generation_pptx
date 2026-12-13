"""Live: ретривер mcp на настоящих моделях векторов (метки live и integration, вручную).

Проверяет [Проверить] из плана: качество выбранной ColBERT-модели и dense на русском,
гибрид не хуже dense. Нужны Qdrant (TEST_QDRANT_*) и модели сервиса models:

    # dense локально (fastembed) или через провайдера (EMBEDDINGS_BASE_URL + ключ)
    EMBEDDINGS_BASE_URL=local EMBEDDINGS_MODEL=intfloat/multilingual-e5-large \
    COLBERT_MODEL=lightonai/mLateOn FASTEMBED_CACHE=~/.cache/pptxgen-fastembed \
    uv run pytest -m "live and integration" mcp/tests/integration/test_live_retriever.py -s

Первый запуск скачивает модели с Hugging Face (~3,5 ГБ). Метрики печатаются в вывод.
"""

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from golden import load_golden, mean, recall_at_k
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.retriever import Retriever
from models_service.main import load_encoders
from models_service.provider import FakeProvider
from models_service.roles import build_roles
from models_service.service import ModelsService
from models_service.settings import Settings
from vector_points import points, query

pytestmark = [
    pytest.mark.live,
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("EMBEDDINGS_MODEL"), reason="нужен EMBEDDINGS_MODEL"),
]
K = 5
CACHE = os.path.expanduser(os.environ.get("FASTEMBED_CACHE", ""))


@pytest.fixture
async def setup(qdrant: Any) -> AsyncIterator[tuple[Retriever, ModelsService]]:
    settings = Settings(llm_provider_mode="real", fastembed_cache=CACHE)
    roles = build_roles(settings)
    encoders, status = load_encoders(settings, roles)
    if any(value != "ok" for value in status.values()):
        pytest.fail(f"модели не готовы: {status}")
    service = ModelsService(settings, roles, FakeProvider(), encoders=encoders)
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"live_{uuid.uuid4().hex[:8]}", settings.dense_dim, settings.colbert_dim)
    await ensure_collection(client, spec)
    yield Retriever(client, spec), service
    await client.delete_collection(spec.name)
    await client.close()


async def test_golden_recall_on_real_models(setup: tuple[Retriever, ModelsService]) -> None:
    retriever, service = setup
    golden = load_golden()
    job = str(uuid.uuid4())
    indexed = await retriever.index("alice", await points(service, golden.chunks, job))
    assert indexed.indexed == len(golden.chunks)

    recall: dict[str, float] = {}
    semantic: dict[str, float] = {}
    for strategy in ("dense", "sparse", "hybrid", "hybrid_colbert"):
        scores, semantic_scores = [], []
        for q in golden.queries:
            vectors = await query(service, q.text, strategy)
            result = await retriever.search("alice", job, vectors, top_k=10, strategy=strategy)
            score = recall_at_k([h.chunk_id for h in result.results], q.relevant, K)
            scores.append(score)
            if q.semantic:
                semantic_scores.append(score)
        recall[strategy] = round(mean(scores), 3)
        semantic[strategy] = round(mean(semantic_scores), 3)
    print(f"\nrecall@{K}, все запросы: {recall}\nrecall@{K}, смысловые: {semantic}")
    assert recall["hybrid_colbert"] >= recall["dense"]
    assert recall["hybrid"] >= recall["dense"] - 0.05  # RRF может уступить на 1 запрос
    assert recall["hybrid_colbert"] >= 0.85  # [Проверить] порог после первого прогона
    assert semantic["dense"] >= 0.5  # смысловые запросы без общих слов находит только dense
