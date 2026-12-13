"""Интеграция: учёт расхода llm в настоящем Postgres; mcp и backend по настоящему HTTP.

mcp стартует своим кодом (S3, Qdrant и кэш Redis — настоящие) в uvicorn; backend — тоже
в uvicorn и отвечает mcp на запросы доступа. llm вызывает mcp клиентом McpClient с JWT llm,
как в compose: llm → mcp → backend /internal/authz/check → S3.
"""

import contextlib
import os
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
import redis
from app.adapters.memory import FakeLlmClient, MemoryFileStore, MemoryRepository, eicar_bytes
from app.api.deps import Container
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from llm_engine.clients.mcp import McpClient
from llm_engine.db.migrate import make_engine, upgrade
from llm_engine.ports import RunContext, ServiceError
from llm_engine.settings import Settings as LlmSettings
from llm_engine.usage import UsageEntry, UsageStore
from mcp_service.server import create_app as create_mcp
from mcp_service.settings import Settings as McpSettings
from pptxgen_contracts.testing import private_key, signer, trusted
from pydantic import SecretStr
from stack import Uvicorn

pytestmark = pytest.mark.integration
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
    assert (summary.calls, summary.tokens_in) == (2, 300)  # отказ по бюджету — не вызов
    assert summary.cost_usd == Decimal("0.20")
    assert usage.spent("missing", "alice") == Decimal(0)


# ---------------------------------------------------------------- mcp и backend по HTTP

JOB = str(uuid.uuid4())
OWNER = "alice-it"


@pytest.fixture
def mcp_url(s3: Any, qdrant: Any, redis_url: str) -> Iterator[str]:
    client = boto3.client(
        "s3",
        endpoint_url=s3.endpoint,
        aws_access_key_id=s3.access_key,
        aws_secret_access_key=s3.secret_key,
        region_name="us-east-1",
    )
    with contextlib.suppress(client.exceptions.BucketAlreadyOwnedByYou):
        client.create_bucket(Bucket=BUCKET)
    client.put_object(Bucket=BUCKET, Key=f"uploads/{OWNER}/{JOB}/clean.pdf", Body=b"%PDF-1.7 ok")
    client.put_object(
        Bucket=BUCKET, Key=f"uploads/{OWNER}/{JOB}/virus.pdf", Body=b"%PDF-1.7 " + eicar_bytes()
    )
    # backend: отвечает mcp на запросы прав (пользователь есть, задача — ещё загрузка)
    backend_settings = BackendSettings(
        env="test", jwt_secret=SecretStr("s" * 40), trusted_service_keys=trusted("mcp")
    )
    repo = MemoryRepository()
    repo.create_user("alice", "hash", OWNER)
    files = MemoryFileStore()
    container = Container(backend_settings, repo, files, FakeLlmClient(files), autostart=False)
    backend = Uvicorn(create_backend(backend_settings, run_startup=False, container=container))
    settings = McpSettings(
        service_jwt_private_key=SecretStr(private_key("mcp")),
        trusted_service_keys=trusted("llm"),
        backend_url=backend.url,
        redis_url=SecretStr(redis_url),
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
    mcp = Uvicorn(create_mcp(settings))
    yield mcp.url
    mcp.stop()
    backend.stop()


def upload_ctx() -> RunContext:
    """Как в POST /jobs: задачи в базе ещё нет, проверяются файлы этой загрузки."""
    return RunContext(OWNER, uuid.uuid4(), uuid.UUID(JOB), Decimal("0.20"), step="scan_file")


def test_scan_file_over_http_with_rights_from_backend(mcp_url: str, redis_url: str) -> None:
    models = McpClient(mcp_url, signer("llm"), 30)
    clean = models.call(upload_ctx(), "scan_file", {"key": f"uploads/{OWNER}/{JOB}/clean.pdf"})
    infected = models.call(upload_ctx(), "scan_file", {"key": f"uploads/{OWNER}/{JOB}/virus.pdf"})
    assert (clean["verdict"], infected["verdict"]) == ("clean", "infected")
    cached = redis.Redis.from_url(redis_url).keys("mcp:authz:*")
    assert cached  # ответ backend о доступе закэширован в Redis


def test_mcp_rejects_unknown_signer(mcp_url: str) -> None:
    forged = McpClient(mcp_url, signer("backend"), 10)  # backend в mcp напрямую не ходит
    with pytest.raises(ServiceError):
        forged.call(upload_ctx(), "scan_file", {"key": f"uploads/{OWNER}/{JOB}/clean.pdf"})


def test_mcp_tool_error_for_missing_or_foreign_key(mcp_url: str) -> None:
    models = McpClient(mcp_url, signer("llm"), 10)
    with pytest.raises(ServiceError) as missing:
        models.call(upload_ctx(), "scan_file", {"key": f"uploads/{OWNER}/{JOB}/missing.pdf"})
    assert missing.value.code == "tool_error"
    with pytest.raises(ServiceError) as foreign:
        models.call(upload_ctx(), "scan_file", {"key": f"uploads/bob/{JOB}/clean.pdf"})
    assert foreign.value.code == "forbidden"
    with pytest.raises(ServiceError):
        models.call(upload_ctx(), "scan_file", {"key": "../../etc/passwd"})


def test_unknown_user_is_denied_by_backend(mcp_url: str) -> None:
    models = McpClient(mcp_url, signer("llm"), 10)
    ctx = RunContext("mallory", uuid.uuid4(), uuid.UUID(JOB), Decimal("0.2"), step="scan")
    with pytest.raises(ServiceError) as denied:
        models.call(ctx, "scan_file", {"key": f"uploads/mallory/{JOB}/clean.pdf"})
    assert denied.value.code == "forbidden"
