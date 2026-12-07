"""Миграции базы llm (Alembic). Сервис применяет их сам при старте.

Реплики llm за llm-lb стартуют одновременно: миграции — под advisory-lock Postgres.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, func, literal, select

from llm_service.settings import Settings

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_LOCK = 0x70707467_00000003  # «pptg» + номер: блокировка миграций базы llm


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
