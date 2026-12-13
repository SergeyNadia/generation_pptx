from collections.abc import Iterator

import pytest
from mcp_service.qdrant_store import CollectionSpec
from mcp_service.server import MCP_PATH, create_app
from mcp_service.settings import Settings
from pptxgen_contracts.testing import auth, trusted
from pptxgen_contracts.vectors import COLBERT_VECTOR, DENSE_VECTOR, SPARSE_VECTOR
from qdrant_client import models as qm
from starlette.testclient import TestClient

TOKEN = auth("llm", "mcp", "alice", ("tools",), run_id="r1", job_id="j1")
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pptxgen-test", "version": "0"},
    },
}


def offline_app(allowed_hosts: str = "testserver") -> TestClient:
    settings = Settings(trusted_service_keys=trusted("llm"), mcp_allowed_hosts=allowed_hosts)
    return TestClient(create_app(settings, run_startup=False))


@pytest.fixture
def client() -> Iterator[TestClient]:
    with offline_app() as test_client:
        yield test_client


def test_health_without_token(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "mcp"


def test_mcp_requires_token(client: TestClient) -> None:
    assert client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS).status_code == 401
    wrong = {**MCP_HEADERS, "Authorization": "Bearer wrong"}
    assert client.post(MCP_PATH, json=INITIALIZE, headers=wrong).status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        auth("mcp", "mcp", "alice", ("tools",)),  # mcp не вызывает сам себя
        auth("llm", "models", "alice", ("tools",)),  # токен для другого сервиса
        auth("llm", "mcp", "alice", ("models",)),  # нет права tools
        auth("backend", "mcp", "alice", ("tools",)),  # backend не вызывает mcp
    ],
)
def test_mcp_rejects_wrong_issuer_audience_scope(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.post(MCP_PATH, json=INITIALIZE, headers={**MCP_HEADERS, **headers})
    assert response.status_code == 401


def test_mcp_initialize_with_token(client: TestClient) -> None:
    headers = {**MCP_HEADERS, **TOKEN}
    response = client.post(MCP_PATH, json=INITIALIZE, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["serverInfo"]["name"] == "pptxgen-mcp"


def test_dns_rebinding_protection_rejects_foreign_host() -> None:
    with offline_app("mcp:*") as foreign:
        headers = {**MCP_HEADERS, **TOKEN}
        response = foreign.post(MCP_PATH, json=INITIALIZE, headers=headers)
        assert response.status_code in (400, 403, 421)


async def test_ping_tool_in_process() -> None:
    from mcp import Client
    from mcp_service.server import build_server

    async with Client(build_server()) as mcp_client:
        tools = await mcp_client.list_tools()
        names = {tool.name for tool in tools.tools}
        assert names == {
            "ping",
            "scan_file",
            "parse_document",
            "render_preview",
            "check_pptx",
            "build_pptx",
            "inspect_pptx",
            "edit_pptx",
            "find_image",
            "index_chunks",
            "search_chunks",
            "check_prompt",
            "put_eval_file",
        }  # моделей в mcp нет (схема 3.4): ни chat, ни промптов, ни векторов
        result = await mcp_client.call_tool("ping", {})
        assert result.content[0].text == "pong"  # type: ignore[union-attr]


async def test_tool_without_http_token_is_denied() -> None:
    """Вызов не по HTTP (нет JWT) — отказ, даже если сервер собран в том же процессе."""
    from mcp import Client
    from mcp_service.server import build_server

    async with Client(build_server()) as mcp_client:
        result = await mcp_client.call_tool("find_image", {"query": "кофе"})
    assert result.is_error
    assert "forbidden" in result.content[0].text  # type: ignore[union-attr]


def test_collection_spec_matches_section_3_8() -> None:
    spec = CollectionSpec(name="chunks", dense_dim=1024, colbert_dim=128)
    vectors = spec.vectors_config()
    assert set(vectors) == {DENSE_VECTOR, COLBERT_VECTOR}
    assert vectors[DENSE_VECTOR].size == 1024
    assert vectors[DENSE_VECTOR].distance == qm.Distance.COSINE
    colbert = vectors[COLBERT_VECTOR]
    assert colbert.size == 128
    assert colbert.multivector_config is not None
    assert colbert.multivector_config.comparator == qm.MultiVectorComparator.MAX_SIM
    assert colbert.hnsw_config is not None
    assert colbert.hnsw_config.m == 0
    sparse = spec.sparse_vectors_config()
    assert set(sparse) == {SPARSE_VECTOR}
    assert sparse[SPARSE_VECTOR].modifier == qm.Modifier.IDF
