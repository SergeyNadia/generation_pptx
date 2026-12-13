"""Контракт поиска порта Services в llm — FakeServices и настоящий шлюз одинаковы.

http: llm (Gateway) → models (/v1/encode, fake-кодировщики) и mcp (Retriever, доступ у backend)
→ настоящий Qdrant. Чужая задача: фейк ничего не находит, mcp отказывает ещё до Qdrant
(права задачи) — в обоих случаях чужих чанков не видно.
"""

import uuid
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from llm_engine.core.context import ContextBuilder
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext, ServiceError, Services
from mcp_service.qdrant_store import CollectionSpec, make_client
from mcp_service.retriever import Retriever
from mcp_service.server import ServiceState
from pptxgen_contracts.gateway_api import IndexPoint, SearchHit
from stack import build_stack

DENSE, COLBERT = 128, 32
TEXTS = {
    "revenue": "Выручка компании выросла на 12% благодаря продажам в регионах.",
    "staff": "Текучесть персонала сократилась после программы наставничества.",
    "eco": "Выбросы CO2 снижены за счёт перехода на электротранспорт.",
}


@dataclass
class Subject:
    services: Services
    ctx: Callable[[str], RunContext]  # контекст задачи сценария 3 в работе для пользователя


def fake_ctx(owner: str) -> RunContext:
    return RunContext(owner, uuid.uuid4(), uuid.uuid4(), Decimal("0.20"), step="search")


@pytest.fixture(params=["fake", pytest.param("http", marks=pytest.mark.integration)])
def subject(request: pytest.FixtureRequest) -> Iterator[Subject]:
    if request.param == "fake":
        yield Subject(FakeServices(), fake_ctx)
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
    state.retriever = Retriever(client, spec, state.cache)
    stack = build_stack(
        mcp_state=state, models_settings={"dense_dim": DENSE, "colbert_dim": COLBERT}
    )
    yield Subject(stack.gateway, lambda owner: stack.run_context(owner, "from_docs", step="search"))
    stack.close()
    admin.delete_collection(spec.name)
    admin.close()


def index(services: Services, ctx: RunContext) -> list[str]:
    """Как конвейер документов llm: векторы у models, точки — в mcp index_chunks."""
    job = str(ctx.job_id)
    texts = list(TEXTS.values())
    vectors = services.encode(ctx, texts, "document", ["dense", "sparse", "colbert"])
    ids = [str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job}/{name}")) for name in TEXTS]
    points = [
        IndexPoint(
            chunk_id=ids[n],
            job_id=job,
            document_id=str(uuid.uuid5(uuid.NAMESPACE_URL, job)),
            ordinal=n,
            tokens=20,
            text=text,
            source="report.pdf",
            dense=(vectors.dense or [])[n],
            sparse=(vectors.sparse or [])[n],
            colbert=(vectors.colbert or [])[n],
        ).model_dump(mode="json")
        for n, text in enumerate(texts)
    ]
    answer = services.call_tool(ctx, "index_chunks", {"points": points, "replace_documents": True})
    assert answer["indexed"] == len(points)
    return ids


def search(
    services: Services, ctx: RunContext, query: str, job: uuid.UUID | None = None
) -> list[SearchHit]:
    return ContextBuilder(services, top_k=10).search(ctx, job or ctx.job_id, query)


def test_index_then_search_finds_relevant_first(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    ids = index(subject.services, ctx)
    hits = search(subject.services, ctx, "как изменилась выручка")
    assert hits
    assert hits[0].chunk_id == ids[0]
    assert hits[0].text == TEXTS["revenue"]  # текст — из payload точки
    assert hits[0].source == "report.pdf"
    assert all(hits[i].score >= hits[i + 1].score for i in range(len(hits) - 1))


def nothing_or_denied(call: Callable[[], list[Any]]) -> None:
    code = ""
    try:
        result = call()
    except ServiceError as error:
        code, result = error.code, []
    assert result == []
    assert code in ("", "forbidden")


def test_search_is_scoped_by_owner_and_job(subject: Subject) -> None:
    alice = subject.ctx("alice")
    index(subject.services, alice)
    bob = subject.ctx("bob")
    nothing_or_denied(lambda: search(subject.services, bob, "выручка", alice.job_id))
    nothing_or_denied(lambda: search(subject.services, alice, "выручка", uuid.uuid4()))


def test_reindex_does_not_duplicate(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    for _ in range(2):
        index(subject.services, ctx)
    hits = search(subject.services, ctx, "выручка персонал выбросы")
    assert len(hits) == len({h.chunk_id for h in hits}) == len(TEXTS)


def test_encode_returns_same_width_vectors(subject: Subject) -> None:
    ctx = subject.ctx("alice")
    vectors = subject.services.encode(ctx, ["выручка", "персонал", "выбросы"], "query", ["dense"])
    assert len(vectors.dense or []) == 3
    assert len({len(v) for v in vectors.dense or []}) == 1


def test_http_search_without_qdrant_is_clear_error() -> None:
    """mcp без Qdrant: llm получает ServiceError, а не падение."""
    stack = build_stack()
    try:
        ctx = stack.run_context("alice", "from_docs")
        with pytest.raises(ServiceError):
            search(stack.gateway, ctx, "выручка")
    finally:
        stack.close()
