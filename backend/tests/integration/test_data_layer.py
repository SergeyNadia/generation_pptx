"""Интеграция backend: Postgres (роли, миграции app, в т. ч. 0004 — чанки ушли в Qdrant)
и SeaweedFS (S3). База checkpoints теперь у llm (роль llm_user), app_user к ней доступа нет."""

import uuid
from collections.abc import Iterator
from typing import Any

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
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from pptxgen_contracts.testing import private_key
from pydantic import SecretStr
from sqlalchemy import Engine, inspect

pytestmark = pytest.mark.integration

APP_TABLES = {
    "users",
    "jobs",
    "presentations",
    "presentation_versions",
    "documents",
    "slide_sources",
}


def settings_for(pg: Any, s3: Any | None = None, bucket: str = "pptxgen-test") -> Settings:
    extra: dict[str, Any] = {}
    if s3 is not None:
        extra = {
            "s3_endpoint": s3.endpoint,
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
        service_jwt_private_key=SecretStr(private_key("backend")),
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
        ("app_user", "checkpoints", False),  # чекпоинты графа ведёт llm
        ("app_user", "llm", False),
        ("app_user", "postgres", False),
        ("llm_user", "llm", True),
        ("llm_user", "app", False),
        ("llm_user", "checkpoints", True),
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


def test_migration_0004_moves_chunks_out(engine: Engine) -> None:
    """0004: таблицы chunks нет, slide_sources.chunk_id — просто id точки Qdrant (без FK);
    откат возвращает таблицу chunks."""
    migrate.upgrade(engine)
    inspector = inspect(engine)
    assert "chunks" not in inspector.get_table_names()
    assert inspector.get_foreign_keys("slide_sources") == [
        fk for fk in inspector.get_foreign_keys("slide_sources") if fk["referred_table"] != "chunks"
    ]
    migrate.downgrade(engine, "0003")
    assert "chunks" in inspect(engine).get_table_names()
    migrate.upgrade(engine)
    assert "chunks" not in inspect(engine).get_table_names()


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
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket="pptxgen-test",
    )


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


def test_bucket_creation_is_safe_for_parallel_replicas(s3: Any) -> None:
    """Реплики backend и worker стартуют одновременно: второй create_bucket не роняет старт."""
    settings = settings_for_s3(s3).model_copy(update={"s3_bucket": f"race-{uuid.uuid4().hex[:8]}"})
    first, second = make_filestore(settings), make_filestore(settings)
    first.ensure_bucket()
    second._s3.head_bucket = lambda **_: (_ for _ in ()).throw(  # type: ignore[method-assign]
        ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "Head")
    )
    second.ensure_bucket()  # «нет бакета» → create → уже создан соседом: не ошибка


# ---------------------------------------------------------------- старт сервиса


def test_backend_startup_prepares_everything(pg: Any, s3: Any) -> None:
    settings = settings_for(pg, s3, bucket=f"pptxgen-start-{uuid.uuid4().hex[:8]}")
    with TestClient(create_app(settings)) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    assert response.json()["checks"] == {"postgres": "ok", "s3": "ok"}


def test_parallel_migrations_do_not_conflict(pg: Any) -> None:
    """Несколько реплик мигрируют одновременно: advisory-lock, схема одна, ошибок нет."""
    import threading

    settings = settings_for(pg)
    errors: list[BaseException] = []

    def migrate_once() -> None:
        engine = make_engine(settings)
        try:
            migrate.upgrade(engine)
        except BaseException as error:
            errors.append(error)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=migrate_once) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
