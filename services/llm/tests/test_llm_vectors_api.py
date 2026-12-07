"""/v1/encode: векторы для ретривера mcp (dense с кэшем, sparse BM25, ColBERT), бюджет, учёт."""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_service.main import create_app
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore, UsageEntry
from llm_service.vectors import Bm25Encoder, Encoders, FakeColbert, FakeDense, ProviderDense
from pptxgen_contracts.cache import MemoryCache
from pptxgen_contracts.testing import auth, trusted
from pptxgen_contracts.vectors import decode_matrix
from pydantic import SecretStr

RUN = {"run_id": "run-5", "budget_usd": "0.20", "step": "index"}
AUTH = auth("mcp", "llm", "alice", ("llm",), **RUN)
DENSE, COLBERT = 32, 16


@dataclass
class Harness:
    client: TestClient
    usage: MemoryUsageStore
    tracer: MemoryTracer
    cache: MemoryCache

    def encode(self, texts: list[str], **body: Any) -> httpx.Response:
        return self.client.post("/v1/encode", json={"texts": texts, **body}, headers=AUTH)


def make(mode: str = "fake", encoders: Encoders | None = None, **overrides: Any) -> Harness:
    settings = Settings(
        trusted_service_keys=trusted("mcp"),
        llm_provider_mode=mode,
        openrouter_api_key=SecretStr("sk-or-v1-shared"),
        dense_dim=DENSE,
        colbert_dim=COLBERT,
        **overrides,
    )
    usage, tracer, cache = MemoryUsageStore(), MemoryTracer(), MemoryCache("llm:")
    encoders = encoders or Encoders(Bm25Encoder(), FakeDense(DENSE), FakeColbert(COLBERT))
    service = LlmService(
        settings,
        build_roles(settings),
        FakeProvider(),
        usage,
        tracer,
        encoders=encoders,
        cache=cache,
    )
    client = TestClient(create_app(settings, run_startup=False, service=service))
    return Harness(client, usage, tracer, cache)


# ---------------------------------------------------------------- dense


def test_encode_dense_returns_vectors_and_logs_usage() -> None:
    h = make()
    response = h.encode(["выручка", "прибыль"], mode="query")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["dense"]) == 2
    assert all(len(v) == DENSE for v in body["dense"])
    assert body["sparse"] is None
    assert body["colbert"] is None
    assert body["model"] == f"fake/dense-{DENSE}"
    [entry] = h.usage.entries
    assert (entry.role, entry.endpoint, entry.status, entry.owner_id) == (
        "embeddings",
        "embed",
        "ok",
        "alice",
    )
    [event] = h.tracer.events
    assert event.kind == "embedding"


def test_encode_rejects_when_budget_spent() -> None:
    h = make()
    h.usage.record(
        UsageEntry("run-5", "alice", "slide-writer", "m", "chat", 1, 1, Decimal("0.20"), "ok", 1)
    )
    response = h.encode(["а"])
    assert (response.status_code, response.json()["code"]) == (402, "budget_exceeded")
    assert h.usage.entries[-1].status == "budget_exceeded"


def test_encode_requires_configured_role_in_real_mode() -> None:
    h = make("real", encoders=Encoders(Bm25Encoder(), None, FakeColbert(COLBERT)))
    response = h.encode(["а"])
    assert (response.status_code, response.json()["code"]) == (503, "role_not_configured")


def provider_harness(calls: list[int], status: int = 200) -> Harness:
    settings = Settings(openrouter_api_key=SecretStr("k"), embeddings_model="openai/emb")

    def handler(request: httpx.Request) -> httpx.Response:
        count = len(json.loads(request.content)["input"])
        calls.append(count)
        if status != 200:
            return httpx.Response(status, json={"error": "boom"})
        return httpx.Response(
            200,
            json={
                "data": [{"index": i, "embedding": [0.25 + i] * DENSE} for i in range(count)],
                "usage": {"prompt_tokens": 11, "cost": 0.0002},
            },
        )

    dense = ProviderDense(
        build_roles(settings)["embeddings"], DENSE, 5, httpx.MockTransport(handler)
    )
    return make(
        "real",
        encoders=Encoders(Bm25Encoder(), dense, FakeColbert(COLBERT)),
        embeddings_model="openai/emb",
    )


def test_encode_through_provider_counts_cost() -> None:
    h = provider_harness([])
    body = h.encode(["а"]).json()
    assert body["usage"] == {"tokens_in": 11, "tokens_out": 0, "cost_usd": "0.0002"}
    assert h.usage.entries[-1].model == "openai/emb"


def test_dense_cache_skips_provider_for_known_texts() -> None:
    """Кэш эмбеддингов (замечание п. 5): повторная индексация не платит провайдеру."""
    calls: list[int] = []
    h = provider_harness(calls)
    first = h.encode(["раз", "два"]).json()
    assert (first["cached"], calls) == (0, [2])
    second = h.encode(["два", "три", "раз"]).json()
    assert second["cached"] == 2
    assert calls == [2, 1]  # к провайдеру ушёл только «три»
    assert second["dense"][0] == first["dense"][1]
    assert second["dense"][2] == first["dense"][0]
    assert second["usage"]["tokens_in"] == 11  # оплачен один вызов
    query = h.encode(["раз"], mode="query").json()  # другой режим — другой ключ кэша
    assert query["cached"] == 0


def test_encode_provider_failure_is_503_and_logged() -> None:
    h = provider_harness([], status=500)
    response = h.encode(["а"])
    assert (response.status_code, response.json()["code"]) == (503, "embeddings_failed")
    assert h.usage.entries[-1].status == "error"


# ---------------------------------------------------------------- sparse и ColBERT


def test_encode_all_three_kinds_for_documents() -> None:
    h = make()
    response = h.encode(
        ["Раздел 1. Выручка компании выросла", "Склад в Казани"],
        kinds=["dense", "sparse", "colbert"],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["dense"]) == len(body["sparse"]) == len(body["colbert"]) == 2
    sparse = body["sparse"][0]
    assert sparse["indices"]
    assert len(sparse["indices"]) == len(sparse["values"])
    assert all(len(row) == COLBERT for row in decode_matrix(body["colbert"][0]))


def test_sparse_only_does_not_spend_on_embeddings() -> None:
    h = make()
    body = h.encode(["рост выручки"], mode="query", kinds=["sparse"]).json()
    assert body["dense"] is None
    assert h.usage.entries == []


@pytest.mark.parametrize("kinds", [[], ["bm25"]])
def test_encode_validates_kinds(kinds: list[str]) -> None:
    assert make().encode(["а"], kinds=kinds).status_code == 422


def test_encode_requires_mcp_token() -> None:
    h = make()
    assert h.client.post("/v1/encode", json={"texts": ["а"]}).status_code == 401
    backend = auth("backend", "llm", "alice", ("llm",), **RUN)
    assert h.client.post("/v1/encode", json={"texts": ["а"]}, headers=backend).status_code == 401


def test_tokens_for_embeddings_use_model_tokenizer_when_available() -> None:
    class CountingDense(FakeDense):
        def count_tokens(self, texts: list[str]) -> list[int]:
            return [len(t.split()) + 2 for t in texts]

    h = make(encoders=Encoders(Bm25Encoder(), CountingDense(DENSE), FakeColbert(COLBERT)))
    body = h.client.post(
        "/v1/tokens", json={"role": "embeddings", "texts": ["раз два три"]}, headers=AUTH
    ).json()
    assert body == {"counts": [5], "estimated": False, "method": f"tokenizer:fake/dense-{DENSE}"}
    other = h.client.post(
        "/v1/tokens", json={"role": "slide-writer", "texts": ["раз два три"]}, headers=AUTH
    ).json()
    assert other["estimated"] is True
