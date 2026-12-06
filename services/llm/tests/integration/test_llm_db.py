"""Этап 1, интеграция: миграции базы llm и старт сервиса."""

from collections.abc import Iterator
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from llm_service.db import migrate
from llm_service.db.models import Base
from llm_service.main import create_app
from llm_service.settings import Settings
from pydantic import SecretStr
from sqlalchemy import Engine, inspect

pytestmark = pytest.mark.integration


def settings_for(pg: Any) -> Settings:
    return Settings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        llm_db_password=SecretStr(pg.llm_password),
        llm_service_token=SecretStr("t"),
    )


@pytest.fixture
def engine(pg: Any) -> Iterator[Engine]:
    eng = migrate.make_engine(settings_for(pg))
    yield eng
    eng.dispose()


def test_llm_migrations_up_down_up(engine: Engine) -> None:
    migrate.upgrade(engine)
    assert "usage_log" in inspect(engine).get_table_names()
    migrate.downgrade(engine)
    assert "usage_log" not in inspect(engine).get_table_names()
    migrate.upgrade(engine)
    columns = {c["name"] for c in inspect(engine).get_columns("usage_log")}
    assert {"run_id", "owner_id", "role", "model", "tokens_in", "tokens_out", "cost_usd"} <= columns


def test_llm_models_match_migrations(engine: Engine) -> None:
    migrate.upgrade(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_llm_startup_and_health(pg: Any) -> None:
    with TestClient(create_app(settings_for(pg))) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    checks = response.json()["checks"]
    assert checks["postgres"] == "ok"
    assert checks["role:orchestrator"] == "fake"  # LLM_PROVIDER_MODE=fake по умолчанию
