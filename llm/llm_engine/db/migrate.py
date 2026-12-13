"""Базы llm: миграции базы llm (Alembic, usage_log) и таблицы чекпойнтера LangGraph в базе
checkpoints (карта уровня 1: llm → postgres, базы checkpoints и llm).

Реплики llm за llm-lb стартуют одновременно: миграции и setup чекпойнтера — под advisory-lock
Postgres (первая реплика мигрирует, остальные ждут и видят готовую схему).
"""

from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, func, literal, select

from llm_engine.settings import Settings

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_LOCK = 0x70707467_00000003  # «pptg» + номер: блокировка миграций базы llm
CHECKPOINTS_LOCK = 0x70707467_00000002  # блокировка setup чекпойнтера


def make_engine(settings: Settings) -> Engine:
    return create_engine(
        settings.llm_db_url(),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": 5},
    )


def ping(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(select(literal(1)))


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def upgrade(engine: Engine, revision: str = "head") -> None:
    with engine.begin() as connection:
        connection.execute(select(func.pg_advisory_xact_lock(MIGRATION_LOCK)))
        command.upgrade(alembic_config(connection), revision)


def downgrade(engine: Engine, revision: str = "base") -> None:
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), revision)


def setup_checkpointer(conninfo: str) -> None:
    """Создаёт (или обновляет) таблицы PostgresSaver. Повторный вызов безопасен.

    Проверено на langgraph-checkpoint-postgres 3.2.1: `PostgresSaver.setup()` сам
    ведёт версию схемы в таблице checkpoint_migrations.
    """
    from langgraph.checkpoint.postgres import PostgresSaver

    with psycopg.connect(conninfo, autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(%s)", (CHECKPOINTS_LOCK,))
        try:
            with PostgresSaver.from_conn_string(conninfo) as saver:
                saver.setup()
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (CHECKPOINTS_LOCK,))


def make_checkpointer(conninfo: str, max_size: int = 8) -> tuple[Any, Any]:
    """PostgresSaver на пуле соединений (задачи идут в нескольких потоках).

    Параметры соединения — как в документации langgraph-checkpoint-postgres 3.x:
    autocommit, prepare_threshold=0, dict_row.
    """
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    pool: ConnectionPool[Any] = ConnectionPool(
        conninfo,
        min_size=1,
        max_size=max_size,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    return PostgresSaver(pool), pool


def ping_checkpoints(conninfo: str) -> None:
    with psycopg.connect(conninfo, connect_timeout=5) as conn:
        conn.execute("SELECT 1")
