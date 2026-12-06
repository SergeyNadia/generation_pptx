"""Этап 3, интеграция: учёт расхода в настоящем Postgres и MCP по настоящему HTTP.

mcp поднимается uvicorn-ом в отдельном потоке (S3 и Qdrant — настоящие), llm вызывает его
своим MCP-клиентом с Bearer-токеном, как в compose.
"""

import asyncio
import contextlib
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
import uvicorn
from app.adapters.memory import eicar_bytes
from llm_service.db.migrate import make_engine, upgrade
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import McpToolCaller, ToolError
from llm_service.usage import UsageEntry, UsageStore
from mcp_service.server import create_app as create_mcp
from mcp_service.settings import Settings as McpSettings
from pydantic import SecretStr

pytestmark = pytest.mark.integration
MCP_TOKEN = "mcp-integration-token"
CLAMD = os.environ.get("TEST_CLAMD_SOCKET", "/tmp/clamtest/clamd.sock")
BUCKET = "pptxgen-mcp-it"


# ---------------------------------------------------------------- usage_log в Postgres


@pytest.fixture
def usage(pg: Any) -> Iterator[UsageStore]:
    settings = LlmSettings(
        pg_host=pg.host, pg_port=pg.port, llm_db_password=SecretStr(pg.llm_password)
    )
    engine = make_engine(settings)
    upgrade(engine)
    yield UsageStore(engine)
    engine.dispose()


def entry(run: str, owner: str, cost: str, status: str = "ok") -> UsageEntry:
    return UsageEntry(run, owner, "slide-writer", "m", "chat", 100, 20, Decimal(cost), status, 5)


def test_usage_store_sums_by_run_and_owner(usage: UsageStore) -> None:
    run = f"run-{uuid.uuid4().hex[:8]}"
    usage.record(entry(run, "alice", "0.12"))
    usage.record(entry(run, "alice", "0.08"))
    usage.record(entry(run, "alice", "0", status="budget_exceeded"))
    usage.record(entry(run, "bob", "5"))
    assert usage.spent(run, "alice") == Decimal("0.20")
    summary = usage.summary(run, "alice")
    assert (summary.calls, summary.tokens_in, summary.budget_exceeded_calls) == (3, 300, 1)
    assert summary.cost_usd == Decimal("0.20")
    assert usage.spent("missing", "alice") == Decimal(0)


# ---------------------------------------------------------------- MCP по HTTP


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def mcp_url(s3: Any, qdrant: Any) -> Iterator[str]:
    client = boto3.client(
        "s3",
        endpoint_url=s3.endpoint,
        aws_access_key_id=s3.access_key,
        aws_secret_access_key=s3.secret_key,
        region_name="us-east-1",
    )
    with contextlib.suppress(client.exceptions.BucketAlreadyOwnedByYou):
        client.create_bucket(Bucket=BUCKET)
    client.put_object(Bucket=BUCKET, Key="uploads/alice/j1/clean.pdf", Body=b"%PDF-1.7 ok")
    client.put_object(
        Bucket=BUCKET, Key="uploads/alice/j1/virus.pdf", Body=b"%PDF-1.7 " + eicar_bytes()
    )
    settings = McpSettings(
        mcp_service_token=SecretStr(MCP_TOKEN),
        mcp_allowed_hosts="127.0.0.1:*",
        s3_endpoint=s3.endpoint,
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket=BUCKET,
        qdrant_url=qdrant.url,
        qdrant_api_key=SecretStr(qdrant.api_key),
        qdrant_collection=f"it_{uuid.uuid4().hex[:8]}",
        dense_dim=8,
        colbert_dim=4,
        # Настоящий ClamAV, если тестовый clamd запущен; иначе — режим сигнатуры EICAR.
        antivirus_mode="clamav" if Path(CLAMD).exists() else "signature",
        clamd_address=CLAMD,
    )
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_mcp(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.1)
    assert server.started, "mcp не запустился"
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=10)


def test_scan_file_over_http(mcp_url: str) -> None:
    caller = McpToolCaller(mcp_url, MCP_TOKEN, timeout_s=30)
    clean = asyncio.run(caller.call("scan_file", {"key": "uploads/alice/j1/clean.pdf"}))
    infected = asyncio.run(caller.call("scan_file", {"key": "uploads/alice/j1/virus.pdf"}))
    assert (clean["verdict"], infected["verdict"]) == ("clean", "infected")


def test_mcp_rejects_wrong_token(mcp_url: str) -> None:
    caller = McpToolCaller(mcp_url, "wrong-token", timeout_s=10)
    with pytest.raises(ToolError):
        asyncio.run(caller.call("scan_file", {"key": "uploads/alice/j1/clean.pdf"}))


def test_mcp_tool_error_for_missing_or_foreign_key(mcp_url: str) -> None:
    caller = McpToolCaller(mcp_url, MCP_TOKEN, timeout_s=10)
    with pytest.raises(ToolError):
        asyncio.run(caller.call("scan_file", {"key": "uploads/alice/j1/missing.pdf"}))
    with pytest.raises(ToolError):
        asyncio.run(caller.call("scan_file", {"key": "../../etc/passwd"}))
