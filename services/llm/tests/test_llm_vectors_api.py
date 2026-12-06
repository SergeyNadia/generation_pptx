"""Этап 5: /v1/embed, /v1/index, /v1/search без Qdrant — вызовы mcp записываются и проверяются."""

import json
import uuid
from dataclasses import dataclass, field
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
from pptxgen_contracts.vectors import decode_matrix
from pydantic import SecretStr

TOKEN = "llm-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RUN = {"run_id": "run-5", "owner_id": "alice", "budget_usd": "0.20", "step": "index"}
DENSE, COLBERT = 32, 16


@dataclass
class Recorder:
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    reply: dict[str, Any] = field(default_factory=dict)

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls_before = len(self.calls)
        self.calls.append((name, arguments))
        if name == "index_chunks":
            return {"upserted": len(arguments["points"])}
        if name == "delete_chunks":
            return {"deleted": 3}
        if name == "search_chunks":
            return self.reply or {"results": [{"chunk_id": str(uuid.UUID(int=1)), "score": 0.9}]}
        raise AssertionError(f"неожиданный вызов {name} ({calls_before})")


@dataclass
class Harness:
    client: TestClient
    usage: MemoryUsageStore
    tracer: MemoryTracer
    tools: Recorder


def make(mode: str = "fake", encoders: Encoders | None = None, **overrides: Any) -> Harness:
    settings = Settings(
        llm_service_token=SecretStr(TOKEN),
        llm_provider_mode=mode,
        openrouter_api_key=SecretStr("sk-or-v1-shared"),
        dense_dim=DENSE,
        colbert_dim=COLBERT,
        **overrides,
    )
    usage, tracer, tools = MemoryUsageStore(), MemoryTracer(), Recorder()
    encoders = encoders or Encoders(Bm25Encoder(), FakeDense(DENSE), FakeColbert(COLBERT))
    service = LlmService(
        settings, build_roles(settings), FakeProvider(), usage, tracer, tools, encoders=encoders
    )
    client = TestClient(create_app(settings, run_startup=False, service=service))
    return Harness(client, usage, tracer, tools)


def chunk(n: int, text: str = "", job: str = "job-1") -> dict[str, Any]:
    return {
        "chunk_id": str(uuid.UUID(int=n)),
        "job_id": job,
        "document_id": "doc-1",
        "ordinal": n,
        "tokens": 50,
        "text": text or f"Раздел {n}. Выручка компании выросла на {n}%",
    }


# ---------------------------------------------------------------- /v1/embed


def test_embed_returns_vectors_and_logs_usage() -> None:
    h = make()
    response = h.client.post(
        "/v1/embed",
        json={"texts": ["выручка", "прибыль"], "mode": "query", "run": RUN},
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["vectors"]) == 2
    assert all(len(v) == DENSE for v in body["vectors"])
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


def test_embed_rejects_when_budget_spent() -> None:
    h = make()
    h.usage.record(
        UsageEntry("run-5", "alice", "slide-writer", "m", "chat", 1, 1, Decimal("0.20"), "ok", 1)
    )
    response = h.client.post("/v1/embed", json={"texts": ["а"], "run": RUN}, headers=AUTH)
    assert (response.status_code, response.json()["code"]) == (402, "budget_exceeded")
    assert h.usage.entries[-1].status == "budget_exceeded"


def test_embed_requires_configured_role_in_real_mode() -> None:
    h = make("real", encoders=Encoders(Bm25Encoder(), None, FakeColbert(COLBERT)))
    response = h.client.post("/v1/embed", json={"texts": ["а"], "run": RUN}, headers=AUTH)
    assert (response.status_code, response.json()["code"]) == (503, "role_not_configured")


def test_embed_through_provider_counts_cost() -> None:
    settings = Settings(openrouter_api_key=SecretStr("k"), embeddings_model="openai/emb")

    def handler(request: httpx.Request) -> httpx.Response:
        count = len(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={
                "data": [{"index": i, "embedding": [0.5] * DENSE} for i in range(count)],
                "usage": {"prompt_tokens": 11, "cost": 0.0002},
            },
        )

    dense = ProviderDense(
        build_roles(settings)["embeddings"], DENSE, 5, httpx.MockTransport(handler)
    )
    h = make(
        "real",
        encoders=Encoders(Bm25Encoder(), dense, FakeColbert(COLBERT)),
        embeddings_model="openai/emb",
    )
    body = h.client.post("/v1/embed", json={"texts": ["а"], "run": RUN}, headers=AUTH).json()
    assert body["usage"] == {"tokens_in": 11, "tokens_out": 0, "cost_usd": "0.0002"}
    assert h.usage.entries[-1].model == "openai/emb"


def test_embed_provider_failure_is_503_and_logged() -> None:
    settings = Settings(openrouter_api_key=SecretStr("k"), embeddings_model="openai/emb")
    dense = ProviderDense(
        build_roles(settings)["embeddings"],
        DENSE,
        5,
        httpx.MockTransport(lambda request: httpx.Response(500, json={"error": "boom"})),
    )
    h = make(
        "real",
        encoders=Encoders(Bm25Encoder(), dense, FakeColbert(COLBERT)),
        embeddings_model="openai/emb",
    )
    response = h.client.post("/v1/embed", json={"texts": ["а"], "run": RUN}, headers=AUTH)
    assert (response.status_code, response.json()["code"]) == (503, "embeddings_failed")
    assert h.usage.entries[-1].status == "error"


# ---------------------------------------------------------------- /v1/index


def test_index_sends_three_vectors_with_owner_from_run() -> None:
    h = make()
    chunks = [chunk(1), chunk(2)]
    response = h.client.post("/v1/index", json={"chunks": chunks, "run": RUN}, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["indexed"] == 2
    [(name, arguments)] = h.tools.calls
    assert name == "index_chunks"
    assert arguments["owner_id"] == "alice"
    point = arguments["points"][0]
    assert {k: point[k] for k in ("chunk_id", "job_id", "document_id", "ordinal", "tokens")} == {
        k: chunks[0][k] for k in ("chunk_id", "job_id", "document_id", "ordinal", "tokens")
    }
    assert len(point["dense"]) == DENSE
    assert point["sparse"]["indices"]
    assert len(point["sparse"]["indices"]) == len(point["sparse"]["values"])
    matrix = decode_matrix(point["colbert"])
    assert all(len(row) == COLBERT for row in matrix)
    assert "text" not in point  # текст чанка хранится в Postgres backend, в Qdrant только векторы
    assert h.usage.entries[-1].endpoint == "index"


def test_index_splits_large_payload_into_batches() -> None:
    h = make(mcp_max_payload_bytes=20_000)
    long_text = " ".join(f"термин{i}" for i in range(300))
    chunks = [chunk(n, long_text) for n in range(1, 7)]
    response = h.client.post("/v1/index", json={"chunks": chunks, "run": RUN}, headers=AUTH)
    assert response.json()["indexed"] == 6
    batches = [len(args["points"]) for _, args in h.tools.calls]
    assert len(batches) > 1
    assert sum(batches) == 6
    for _, args in h.tools.calls:
        assert len(args["points"]) == 1 or len(json.dumps(args)) <= 20_000


def test_index_rejects_bad_chunk_id() -> None:
    h = make()
    bad = {**chunk(1), "chunk_id": "../../etc"}
    response = h.client.post("/v1/index", json={"chunks": [bad], "run": RUN}, headers=AUTH)
    assert response.status_code == 422
    assert h.tools.calls == []


# ---------------------------------------------------------------- /v1/search


@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        ("hybrid_colbert", {"dense", "sparse", "colbert"}),
        ("hybrid", {"dense", "sparse"}),
        ("dense", {"dense"}),
        ("sparse", {"sparse"}),
    ],
)
def test_search_sends_only_needed_vectors(strategy: str, expected: set[str]) -> None:
    h = make()
    body = {"query": "рост выручки", "job_id": "job-1", "strategy": strategy, "run": RUN}
    response = h.client.post("/v1/search", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["results"] == [{"chunk_id": str(uuid.UUID(int=1)), "score": 0.9}]
    [(name, arguments)] = h.tools.calls
    assert name == "search_chunks"
    assert arguments["owner_id"] == "alice"
    assert arguments["job_id"] == "job-1"
    assert arguments["strategy"] == strategy
    assert {k for k in ("dense", "sparse", "colbert") if k in arguments} == expected
    if "colbert" in expected:
        assert all(len(row) == COLBERT for row in decode_matrix(arguments["colbert"]))


def test_sparse_search_does_not_spend_on_embeddings() -> None:
    h = make()
    body = {"query": "рост выручки", "job_id": "job-1", "strategy": "sparse", "run": RUN}
    h.client.post("/v1/search", json=body, headers=AUTH)
    assert [e.endpoint for e in h.usage.entries] == []
    assert [e.kind for e in h.tracer.events] == ["retriever"]


def test_search_owner_cannot_be_overridden() -> None:
    h = make()
    body = {"query": "q", "job_id": "job-1", "owner_id": "mallory", "run": RUN}
    assert h.client.post("/v1/search", json=body, headers=AUTH).status_code == 422


def test_vector_endpoints_require_service_token() -> None:
    h = make()
    for path, body in (
        ("/v1/embed", {"texts": ["а"], "run": RUN}),
        ("/v1/index", {"chunks": [chunk(1)], "run": RUN}),
        ("/v1/search", {"query": "q", "job_id": "j", "run": RUN}),
    ):
        assert h.client.post(path, json=body).status_code == 401
    assert h.tools.calls == []


def test_index_with_replace_deletes_stale_points_after_upsert() -> None:
    h = make()
    chunks = [chunk(1), chunk(2), {**chunk(3, job="job-2"), "document_id": "doc-9"}]
    body = {"chunks": chunks, "replace_documents": True, "run": RUN}
    response = h.client.post("/v1/index", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 6
    names = [name for name, _ in h.tools.calls]
    assert names == ["index_chunks", "delete_chunks", "delete_chunks"]
    deletes = [args for name, args in h.tools.calls if name == "delete_chunks"]
    assert [(d["job_id"], d["document_ids"]) for d in deletes] == [
        ("job-1", ["doc-1"]),
        ("job-2", ["doc-9"]),
    ]
    assert all(d["owner_id"] == "alice" for d in deletes)
    assert set(deletes[0]["keep_ids"]) == {c["chunk_id"] for c in chunks}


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
