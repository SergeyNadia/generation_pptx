"""Интеграция: базы llm (usage_log) и checkpoints (LangGraph) — обе у роли llm_user (уровень 3).

Миграции llm вверх/вниз, чекпойнтер Postgres, восстановление задачи с чекпоинта, учёт
расходов в Postgres, старт сервиса llm и /health. Роль app_user к этим базам доступа не имеет.
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from engine_kit import OWNER, ctx
from fastapi.testclient import TestClient
from llm_engine.db import migrate
from llm_engine.db.models import Base
from llm_engine.main import create_app
from llm_engine.settings import Settings
from llm_engine.usage import UsageEntry, UsageStore
from pptxgen_contracts.testing import private_key
from pydantic import SecretStr
from sqlalchemy import Engine, inspect

pytestmark = pytest.mark.integration


def settings_for(pg: Any) -> Settings:
    return Settings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        llm_db_password=SecretStr(pg.llm_password),
        service_jwt_private_key=SecretStr(private_key("llm")),
        models_url="http://127.0.0.1:9",
        mcp_url="http://127.0.0.1:9",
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


def test_usage_in_postgres_per_run_and_owner(engine: Engine) -> None:
    migrate.upgrade(engine)
    store = UsageStore(engine)
    run = ctx()
    for owner, cost in ((OWNER, "0.05"), (OWNER, "0.07"), ("bob", "1.00")):
        store.record(UsageEntry(str(run.run_id), owner, "slide-writer", "m", "chat", 10, 2,
                                Decimal(cost), "ok", 5))  # fmt: skip
    assert store.spent(str(run.run_id), OWNER) == Decimal("0.12")
    summary = store.summary(str(run.run_id), OWNER)
    assert (summary.calls, summary.tokens_in, summary.cost_usd) == (2, 20, Decimal("0.12"))


def test_checkpointer_setup_and_resume(pg: Any) -> None:
    """Чекпоинты графа — в базе checkpoints: прерванная задача продолжается с того же места."""
    from langgraph.graph import END, START, StateGraph
    from typing_extensions import TypedDict

    settings = settings_for(pg)
    conninfo = settings.checkpoints_conninfo()
    migrate.setup_checkpointer(conninfo)
    migrate.setup_checkpointer(conninfo)  # повторный вызов безопасен
    checkpointer, pool = migrate.make_checkpointer(conninfo)
    calls: list[str] = []
    fail = {"once": True}

    class State(TypedDict):
        steps: list[str]

    def first(state: State) -> dict[str, Any]:
        calls.append("first")
        return {"steps": [*state["steps"], "first"]}

    def second(state: State) -> dict[str, Any]:
        calls.append("second")
        if fail["once"]:
            fail["once"] = False
            raise RuntimeError("models недоступен")
        return {"steps": [*state["steps"], "second"]}

    builder = StateGraph(State)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    graph = builder.compile(checkpointer=checkpointer)
    config: Any = {"configurable": {"thread_id": str(uuid.uuid4())}}
    with pytest.raises(RuntimeError):
        graph.invoke({"steps": []}, config)
    result = graph.invoke(None, config)
    assert result["steps"] == ["first", "second"]
    assert calls == ["first", "second", "second"]  # первый шаг не повторялся
    migrate.ping_checkpoints(conninfo)
    pool.close()


def test_app_user_has_no_access_to_llm_databases(pg: Any) -> None:
    for db in ("llm", "checkpoints"):
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(host=pg.host, port=pg.port, dbname=db, user="app_user",
                            password=pg.app_password, connect_timeout=5).close()  # fmt: skip


def test_llm_startup_and_health(pg: Any) -> None:
    with TestClient(create_app(settings_for(pg))) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    checks = response.json()["checks"]
    assert (checks["postgres"], checks["checkpoints"]) == ("ok", "ok")
