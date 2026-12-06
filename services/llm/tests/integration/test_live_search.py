"""Этап 5, live: эталонный набор на настоящих моделях (метки live и integration, вручную).

Проверяет [Проверить] из плана: качество выбранной ColBERT-модели и dense на русском,
гибрид не хуже dense. Нужны Qdrant (TEST_QDRANT_*) и модели:

    # dense локально (fastembed) или через провайдера (EMBEDDINGS_BASE_URL + ключ)
    EMBEDDINGS_BASE_URL=local EMBEDDINGS_MODEL=intfloat/multilingual-e5-large \
    COLBERT_MODEL=lightonai/mLateOn FASTEMBED_CACHE=~/.cache/pptxgen-fastembed \
    uv run pytest -m "live and integration" services/llm/tests/integration/test_live_search.py -s

Первый запуск скачивает модели с Hugging Face (~3,5 ГБ). Метрики печатаются в вывод.
"""

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from golden import load_golden, mean, recall_at_k
from llm_service.main import create_app, load_encoders
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.server import ServiceState, build_server
from pydantic import SecretStr

pytestmark = [
    pytest.mark.live,
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("EMBEDDINGS_MODEL"), reason="нужен EMBEDDINGS_MODEL"),
]
AUTH = {"Authorization": "Bearer t"}
RUN = {"run_id": "live-search", "owner_id": "alice", "budget_usd": "0.20", "step": "eval"}
K = 5


CACHE = os.path.expanduser(os.environ.get("FASTEMBED_CACHE", ""))


@pytest.fixture
async def llm(qdrant: Any) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(
        llm_provider_mode="real", llm_service_token=SecretStr("t"), fastembed_cache=CACHE
    )
    roles = build_roles(settings)
    encoders, status = load_encoders(settings, roles)
    if any(value != "ok" for value in status.values()):
        pytest.fail(f"модели не готовы: {status}")
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"live_{uuid.uuid4().hex[:8]}", settings.dense_dim, settings.colbert_dim)
    await ensure_collection(client, spec)
    state = ServiceState(qdrant=client, collection=spec.name, spec=spec)
    service = LlmService(
        settings,
        roles,
        FakeProvider(),
        MemoryUsageStore(),
        MemoryTracer(),
        LocalToolCaller(build_server(state)),
        encoders=encoders,
    )
    app = create_app(settings, run_startup=False, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://llm"
    ) as c:
        yield c
    await client.delete_collection(spec.name)
    await client.close()


async def test_golden_recall_on_real_models(llm: httpx.AsyncClient) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    chunks = [
        {"chunk_id": cid, "job_id": job, "document_id": "report", "ordinal": n, "text": text}
        for n, (cid, text) in enumerate(golden.chunks.items())
    ]
    indexed = await llm.post("/v1/index", json={"chunks": chunks, "run": RUN}, headers=AUTH)
    assert indexed.status_code == 200, indexed.text

    recall: dict[str, float] = {}
    semantic: dict[str, float] = {}
    for strategy in ("dense", "sparse", "hybrid", "hybrid_colbert"):
        scores, semantic_scores = [], []
        for q in golden.queries:
            body = {"query": q.text, "job_id": job, "strategy": strategy, "top_k": 10, "run": RUN}
            response = await llm.post("/v1/search", json=body, headers=AUTH)
            assert response.status_code == 200, response.text
            found = [hit["chunk_id"] for hit in response.json()["results"]]
            score = recall_at_k(found, q.relevant, K)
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
