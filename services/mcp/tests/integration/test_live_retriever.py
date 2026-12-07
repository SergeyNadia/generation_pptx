"""Live: ретривер mcp на настоящих моделях векторов (метки live и integration, вручную).

Проверяет [Проверить] из плана: качество выбранной ColBERT-модели и dense на русском,
гибрид не хуже dense. Нужны Qdrant (TEST_QDRANT_*) и модели llm:

    # dense локально (fastembed) или через провайдера (EMBEDDINGS_BASE_URL + ключ)
    EMBEDDINGS_BASE_URL=local EMBEDDINGS_MODEL=intfloat/multilingual-e5-large \
    COLBERT_MODEL=lightonai/mLateOn FASTEMBED_CACHE=~/.cache/pptxgen-fastembed \
    uv run pytest -m "live and integration" services/mcp/tests/integration/test_live_retriever.py -s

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
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.llm_client import LlmClient
from mcp_service.qdrant_store import CollectionSpec, ensure_collection, make_client
from mcp_service.retriever import Retriever
from pptxgen_contracts.llm_api import IndexChunk, RunInfo
from pptxgen_contracts.testing import signer, trusted

pytestmark = [
    pytest.mark.live,
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("EMBEDDINGS_MODEL"), reason="нужен EMBEDDINGS_MODEL"),
]
RUN = RunInfo(run_id="live-search", owner_id="alice", budget_usd="0.20", step="eval")
K = 5
CACHE = os.path.expanduser(os.environ.get("FASTEMBED_CACHE", ""))


@pytest.fixture
async def retriever(qdrant: Any) -> AsyncIterator[Retriever]:
    settings = Settings(
        llm_provider_mode="real", trusted_service_keys=trusted("mcp"), fastembed_cache=CACHE
    )
    roles = build_roles(settings)
    encoders, status = load_encoders(settings, roles)
    if any(value != "ok" for value in status.values()):
        pytest.fail(f"модели не готовы: {status}")
    service = LlmService(
        settings, roles, FakeProvider(), MemoryUsageStore(), MemoryTracer(), encoders=encoders
    )
    app = create_app(settings, run_startup=False, service=service)
    llm = LlmClient("http://llm", signer("mcp"), transport=httpx.ASGITransport(app=app))
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=True)
    spec = CollectionSpec(f"live_{uuid.uuid4().hex[:8]}", settings.dense_dim, settings.colbert_dim)
    await ensure_collection(client, spec)
    yield Retriever(llm, client, spec)
    await client.delete_collection(spec.name)
    await client.close()
    await llm.aclose()


async def test_golden_recall_on_real_models(retriever: Retriever) -> None:
    golden = load_golden()
    job = str(uuid.uuid4())
    chunks = [
        IndexChunk(chunk_id=cid, job_id=job, document_id="report", ordinal=n, text=text)
        for n, (cid, text) in enumerate(golden.chunks.items())
    ]
    assert (await retriever.index(RUN, chunks)).indexed == len(chunks)

    recall: dict[str, float] = {}
    semantic: dict[str, float] = {}
    for strategy in ("dense", "sparse", "hybrid", "hybrid_colbert"):
        scores, semantic_scores = [], []
        for q in golden.queries:
            result = await retriever.retrieve(RUN, q.text, job, top_k=10, strategy=strategy)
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
