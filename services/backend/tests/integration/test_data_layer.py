"""Этап 1, интеграция: Postgres (роли, миграции, чекпойнтер) и SeaweedFS (S3, подписи)."""

import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.adapters.s3_filestore import ObjectNotFoundError, S3FileStore
from app.core.keys import InvalidKeyError
from app.db import migrate
from app.db.base import Base
from app.db.engine import make_engine
from app.main import create_app, make_filestore
from app.settings import Settings
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, inspect

pytestmark = pytest.mark.integration

APP_TABLES = {
    "users",
    "jobs",
    "presentations",
    "presentation_versions",
    "documents",
    "chunks",
    "slide_sources",
}


def settings_for(pg: Any, s3: Any | None = None, bucket: str = "pptxgen-test") -> Settings:
    extra: dict[str, Any] = {}
    if s3 is not None:
        extra = {
            "s3_endpoint": s3.endpoint,
            "s3_public_endpoint": s3.public_endpoint,
            "s3_access_key": SecretStr(s3.access_key),
            "s3_secret_key": SecretStr(s3.secret_key),
            "s3_bucket": bucket,
        }
    return Settings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        app_db_password=SecretStr(pg.app_password),
        jwt_secret=SecretStr("integration-secret-" + "q" * 32),
        **extra,
    )


def connect_as(pg: Any, user: str, password: str, dbname: str) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=pg.host, port=pg.port, user=user, password=password, dbname=dbname, connect_timeout=5
    )


@pytest.fixture
def engine(pg: Any) -> Iterator[Engine]:
    eng = make_engine(settings_for(pg))
    yield eng
    eng.dispose()


# ---------------------------------------------------------------- роли и доступ


def test_init_script_is_idempotent(pg: Any, pg_init: Any) -> None:
    result = pg_init(pg)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("user", "dbname", "allowed"),
    [
        ("app_user", "app", True),
        ("app_user", "checkpoints", True),
        ("app_user", "llm", False),
        ("app_user", "postgres", False),
        ("llm_user", "llm", True),
        ("llm_user", "app", False),
        ("llm_user", "checkpoints", False),
    ],
)
def test_database_access_matrix(pg: Any, user: str, dbname: str, allowed: bool) -> None:
    password = pg.app_password if user == "app_user" else pg.llm_password
    if allowed:
        with connect_as(pg, user, password, dbname) as conn:
            assert conn.execute("SELECT current_user").fetchone() == (user,)
    else:
        with pytest.raises(psycopg.OperationalError, match="CONNECT privilege"):
            connect_as(pg, user, password, dbname)


def test_public_cannot_connect(pg: Any) -> None:
    admin = f"host={pg.host} port={pg.port} user={pg.admin_user} dbname=postgres"
    intruder = f"intruder_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, password=pg.admin_password, autocommit=True) as conn:
        conn.execute(f"CREATE ROLE {intruder} LOGIN PASSWORD 'x'")
    try:
        for dbname in ("app", "checkpoints", "llm"):
            with pytest.raises(psycopg.OperationalError, match="CONNECT privilege"):
                connect_as(pg, intruder, "x", dbname)
    finally:
        with psycopg.connect(admin, password=pg.admin_password, autocommit=True) as conn:
            conn.execute(f"DROP ROLE {intruder}")


# ---------------------------------------------------------------- миграции app


def test_migrations_up_down_up(engine: Engine) -> None:
    migrate.upgrade(engine)
    assert set(inspect(engine).get_table_names()) >= APP_TABLES
    migrate.downgrade(engine, "base")
    assert set(inspect(engine).get_table_names()) & APP_TABLES == set()
    migrate.upgrade(engine)
    assert set(inspect(engine).get_table_names()) >= APP_TABLES


def test_models_match_migrations(engine: Engine) -> None:
    migrate.upgrade(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"модели расходятся с миграциями: {diff}"


def test_all_tables_have_owner_id_in_database(engine: Engine) -> None:
    migrate.upgrade(engine)
    inspector = inspect(engine)
    for table in APP_TABLES:
        columns = {c["name"]: c for c in inspector.get_columns(table)}
        assert "owner_id" in columns, table
        assert columns["owner_id"]["nullable"] is False, table


# ---------------------------------------------------------------- чекпойнтер LangGraph


def test_checkpointer_tables_created_idempotently(pg: Any) -> None:
    conninfo = settings_for(pg).checkpoints_conninfo()
    migrate.setup_checkpointer(conninfo)
    migrate.setup_checkpointer(conninfo)
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    tables = {r[0] for r in rows}
    assert {"checkpoints", "checkpoint_writes", "checkpoint_migrations"} <= tables


# ---------------------------------------------------------------- S3 (SeaweedFS)


@pytest.fixture
def store(s3: Any) -> S3FileStore:
    filestore = make_filestore(settings_for_s3(s3))
    filestore.ensure_bucket()
    filestore.ensure_bucket()  # повторный вызов безопасен
    return filestore


def settings_for_s3(s3: Any) -> Settings:
    return Settings(
        s3_endpoint=s3.endpoint,
        s3_public_endpoint=s3.public_endpoint,
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket="pptxgen-test",
    )


def _fetch(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 — тестовый адрес
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""


def test_put_get_exists_delete(store: S3FileStore) -> None:
    key = f"uploads/u1/{uuid.uuid4()}/doc.pdf"
    store.put(key, b"%PDF-1.7 test", "application/pdf")
    assert store.exists(key)
    assert store.get(key) == b"%PDF-1.7 test"
    store.delete(key)
    assert not store.exists(key)
    with pytest.raises(ObjectNotFoundError):
        store.get(key)


def test_path_traversal_rejected_before_network(store: S3FileStore) -> None:
    with pytest.raises(InvalidKeyError):
        store.put("uploads/../versions/x.pptx", b"x")
    with pytest.raises(InvalidKeyError):
        store.get("/etc/passwd")


def test_presigned_url_uses_public_host_and_works(store: S3FileStore, s3: Any) -> None:
    key = f"versions/u1/{uuid.uuid4()}/{uuid.uuid4()}.pptx"
    store.put(key, b"PK\x03\x04 pptx", "application/vnd.ms-powerpoint")
    url = store.presign_get(key, ttl_s=60, download_name="Отчёт.pptx")
    assert urlsplit(url).netloc == urlsplit(s3.public_endpoint).netloc
    status, body = _fetch(url)
    assert (status, body) == (200, b"PK\x03\x04 pptx")


def test_presigned_url_breaks_on_other_host(store: S3FileStore, s3: Any) -> None:
    """Почему нужны два адреса: подпись привязана к хосту из публичного адреса."""
    if urlsplit(s3.public_endpoint).netloc == urlsplit(s3.endpoint).netloc:
        pytest.skip("нужен отдельный публичный адрес S3 (TEST_S3_PUBLIC_ENDPOINT)")
    key = f"previews/u1/{uuid.uuid4()}/001.png"
    store.put(key, b"\x89PNG", "image/png")
    url = store.presign_get(key, ttl_s=60)
    internal = urlsplit(s3.endpoint)
    tampered = urlsplit(url)._replace(netloc=internal.netloc).geturl()
    assert tampered != url
    status, _ = _fetch(tampered)
    assert status == 403


def test_presigned_url_expires(store: S3FileStore) -> None:
    key = f"previews/u1/{uuid.uuid4()}/001.png"
    store.put(key, b"\x89PNG", "image/png")
    url = store.presign_get(key, ttl_s=1)
    assert _fetch(url)[0] == 200
    time.sleep(2.5)
    assert _fetch(url)[0] == 403


# ---------------------------------------------------------------- старт сервиса


def test_backend_startup_prepares_everything(pg: Any, s3: Any) -> None:
    settings = settings_for(pg, s3, bucket=f"pptxgen-start-{uuid.uuid4().hex[:8]}")
    with TestClient(create_app(settings)) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    assert response.json()["checks"] == {"postgres": "ok", "checkpoints": "ok", "s3": "ok"}
