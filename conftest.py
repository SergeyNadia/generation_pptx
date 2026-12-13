"""Общие фикстуры интеграционных тестов (метка `integration`).

Адреса берутся из переменных окружения TEST_*. Нет переменных — тесты пропускаются.

ВНИМАНИЕ: фикстура `pg` пересоздаёт базы app, checkpoints, llm и роли app_user, llm_user
на сервере из TEST_PG_ADMIN_DSN. Указывайте только отдельный тестовый сервер.

    TEST_PG_ADMIN_DSN="host=127.0.0.1 port=5432 user=postgres password=... dbname=postgres"
    TEST_S3_ENDPOINT=http://127.0.0.1:8333  TEST_S3_ACCESS_KEY=...  TEST_S3_SECRET_KEY=...
    TEST_QDRANT_URL=http://127.0.0.1:6333  TEST_QDRANT_API_KEY=...
    TEST_REDIS_URL=redis://127.0.0.1:6379/0   (база очищается перед тестом)
"""

import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import mcp
import pytest

# Тесты лежат в папках сервисов (mcp/tests, llm/tests …), и pytest в режиме importlib даёт
# модулю имя «mcp.tests.test_x», подставляя пустой модуль «mcp». Он заслонил бы пакет MCP SDK
# с тем же именем, поэтому настоящий пакет загружается раньше всех тестов.
assert hasattr(mcp, "Client"), "импортирован не MCP SDK, а папка сервиса mcp/"

REPO = Path(__file__).resolve().parent
INIT_SCRIPT = REPO / "postgres/docker/initdb/00-init.sh"
APP_PW = "app-test-pw'@:/%"  # спецсимволы: проверяем экранирование в скрипте и в адресах
LLM_PW = 'llm-test-pw"$ ;'


@dataclass(frozen=True)
class PgServer:
    host: str
    port: int
    admin_user: str
    admin_password: str
    app_password: str = APP_PW
    llm_password: str = LLM_PW


@dataclass(frozen=True)
class S3Server:
    endpoint: str
    access_key: str
    secret_key: str


@dataclass(frozen=True)
class QdrantServer:
    url: str
    api_key: str


def _require(*names: str) -> dict[str, str]:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        pytest.skip(f"нет переменных окружения: {', '.join(missing)}")
    return {n: os.environ[n] for n in names}


def run_init_script(server: PgServer) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PGHOST": server.host,
        "PGPORT": str(server.port),
        "PGPASSWORD": server.admin_password,
        "POSTGRES_USER": server.admin_user,
        "APP_DB_PASSWORD": server.app_password,
        "LLM_DB_PASSWORD": server.llm_password,
    }
    return subprocess.run(
        ["sh", str(INIT_SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


@pytest.fixture(scope="session")
def pg() -> PgServer:
    """Чистый сервер: базы и роли пересозданы init-скриптом из postgres/docker/initdb."""
    dsn = _require("TEST_PG_ADMIN_DSN")["TEST_PG_ADMIN_DSN"]
    if shutil.which("psql") is None:
        pytest.skip("нужен psql в PATH")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(dsn)
    server = PgServer(
        host=str(params.get("host", "127.0.0.1")),
        port=int(params.get("port", 5432)),
        admin_user=str(params.get("user", "postgres")),
        admin_password=str(params.get("password", "")),
    )
    with psycopg.connect(dsn, autocommit=True) as conn:
        for db in ("app", "checkpoints", "llm"):
            conn.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        for role in ("app_user", "llm_user"):
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
    result = run_init_script(server)
    assert result.returncode == 0, result.stderr
    return server


@pytest.fixture(scope="session")
def pg_init() -> Callable[[PgServer], subprocess.CompletedProcess[str]]:
    """Повторный запуск init-скрипта Postgres (проверка идемпотентности)."""
    return run_init_script


@pytest.fixture(scope="session")
def s3() -> S3Server:
    env = _require("TEST_S3_ENDPOINT", "TEST_S3_ACCESS_KEY", "TEST_S3_SECRET_KEY")
    return S3Server(
        endpoint=env["TEST_S3_ENDPOINT"],
        access_key=env["TEST_S3_ACCESS_KEY"],
        secret_key=env["TEST_S3_SECRET_KEY"],
    )


@pytest.fixture(scope="session")
def qdrant() -> QdrantServer:
    env = _require("TEST_QDRANT_URL", "TEST_QDRANT_API_KEY")
    return QdrantServer(url=env["TEST_QDRANT_URL"], api_key=env["TEST_QDRANT_API_KEY"])


@pytest.fixture
def redis_url() -> str:
    """Тестовый Redis (очередь задач, лимит входа, кэш). База очищается перед тестом."""
    env = _require("TEST_REDIS_URL")
    import redis

    client = redis.Redis.from_url(env["TEST_REDIS_URL"])
    client.flushdb()
    client.close()
    return env["TEST_REDIS_URL"]
