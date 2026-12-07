"""Контракт поиска порта ModelClient — FakeModelClient и McpModelClient одинаковы.

http: backend (McpModelClient) → mcp (ретривер, права у backend) → llm (/v1/encode,
fake-кодировщики) → настоящий Qdrant. Чужая задача: фейк ничего не находит, mcp отказывает
ещё до Qdrant (права задачи) — в обоих случаях чужих чанков не видно.
"""

import uuid
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore
from app.core.ports import ModelClient, ModelServiceError, RunContext
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from pptxgen_contracts.llm_api import IndexChunk
from stack import build_stack

DENSE, COLBERT = 128, 32
TEXTS = {
    "revenue": "Выручка компании выросла на 12% благодаря продажам в регионах.",
    "staff": "Текучесть персонала сократилась после программы наставничества.",
    "eco": "Выбросы CO2 снижены за счёт перехода на электротранспорт.",
}


@dataclass
class Subject:
    models: ModelClient
    ctx: Callable[[str], RunContext]  # контекст задачи в работе для пользователя


def fake_ctx(owner: str) -> RunContext:
    return RunContext(owner, uuid.uuid4(), uuid.uuid4(), Decimal("0.20"), step="search")


@pytest.fixture(params=["fake", pytest.param("http", marks=pytest.mark.integration)])
def subject(request: pytest.FixtureRequest) -> Iterator[Subject]:
    if request.param == "fake":
        yield Subject(FakeModelClient(MemoryFileStore()), fake_ctx)
        return
    from qdrant_client import QdrantClient

    qdrant = request.getfixturevalue("qdrant")
    spec = CollectionSpec(f"contract_{uuid.uuid4().hex[:8]}", DENSE, COLBERT)
    with warnings.catch_warnings():  # ключ по HTTP — тестовый Qdrant на 127.0.0.1
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        admin = QdrantClient(url=qdrant.url, api_key=qdrant.api_key)
    admin.create_collection(
        spec.name,
        vectors_config=spec.vectors_config(),
        sparse_vectors_config=spec.sparse_vectors_config(),
    )
    # REST-клиент: соединения откроются в цикле событий uvicorn mcp
    client = make_client(qdrant.url, qdrant.api_key, 6334, prefer_grpc=False)
    state = ServiceState(qdrant=client, collection=spec.name, spec=spec)
    state.retriever = Retriever(None, client, spec, state.cache)  # type: ignore[arg-type]
    stack = build_stack(mcp_state=state, llm_settings={"dense_dim": DENSE, "colbert_dim": COLBERT})
    yield Subject(stack.models, lambda owner: stack.run_context(owner, "from_docs", step="search"))
    stack.close()
    admin.delete_collection(spec.name)
    admin.close()


def chunks(job: str) -> list[IndexChunk]:
    return [
        IndexChunk(
            chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job}/{name}")),
            job_id=job,
            document_id="doc",
            ordinal=n,
            tokens=20,
            text=text,
        )
        for n, (name, text) in enumerate(TEXTS.items())
    ]


def test_index_then_search_finds_relevant_first(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    job = str(ctx.job_id)
    items = chunks(job)
    assert subject.models.index_chunks(ctx, items) == len(items)
    hits = subject.models.search_chunks(ctx, "как изменилась выручка", job, top_k=3)
    assert hits
    assert hits[0].chunk_id == items[0].chunk_id
    assert all(hits[i].score >= hits[i + 1].score for i in range(len(hits) - 1))


def nothing_or_denied(call: Callable[[], list[Any]]) -> None:
    code = ""
    try:
        result = call()
    except ModelServiceError as error:
        code, result = error.code, []
    assert result == []
    assert code in ("", "forbidden")


def test_search_is_scoped_by_owner_and_job(subject: Subject) -> None:
    alice = subject.ctx("alice")
    job = str(alice.job_id)
    subject.models.index_chunks(alice, chunks(job))
    bob = subject.ctx("bob")
    nothing_or_denied(lambda: subject.models.search_chunks(bob, "выручка", job))
    other_job = str(uuid.uuid4())
    nothing_or_denied(lambda: subject.models.search_chunks(alice, "выручка", other_job))


def test_reindex_does_not_duplicate(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    job = str(ctx.job_id)
    for _ in range(2):
        subject.models.index_chunks(ctx, chunks(job))
    hits = subject.models.search_chunks(ctx, "выручка персонал выбросы", job, top_k=10)
    assert len(hits) == len({h.chunk_id for h in hits}) == len(TEXTS)


def test_embed_returns_same_width_vectors(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    vectors = subject.models.embed(ctx, ["выручка", "персонал", "выбросы"], mode="query")
    assert len(vectors) == 3
    assert len({len(v) for v in vectors}) == 1


def test_http_search_without_qdrant_is_clear_error() -> None:
    """mcp без Qdrant: backend получает ModelServiceError, а не падение."""
    stack = build_stack()
    try:
        ctx = stack.run_context("alice", "from_docs")
        with pytest.raises(ModelServiceError):
            stack.models.search_chunks(ctx, "выручка", str(ctx.job_id))
    finally:
        stack.close()
