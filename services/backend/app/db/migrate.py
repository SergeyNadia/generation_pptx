"""Миграции базы app (Alembic) и таблицы чекпойнтера LangGraph в базе checkpoints.

Сервис выполняет их сам при старте: отдельных init-контейнеров нет (раздел 7.1).
"""

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def upgrade(engine: Engine, revision: str = "head") -> None:
    with engine.begin() as connection:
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

    with PostgresSaver.from_conn_string(conninfo) as saver:
        saver.setup()


def ping_checkpoints(conninfo: str) -> None:
    with psycopg.connect(conninfo, connect_timeout=5) as conn:
        conn.execute("SELECT 1")
