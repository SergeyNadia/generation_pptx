"""Миграции базы app (Alembic). Чекпоинты LangGraph (база checkpoints) ведёт сервис llm.

Сервис выполняет их сам при старте: отдельных init-контейнеров нет (раздел 7.1). Реплики
backend и worker стартуют одновременно (замечание п. 5), поэтому миграции идут под
advisory-lock Postgres: первая реплика мигрирует, остальные ждут и видят готовую схему.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, func, select

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_LOCK = 0x70707467_00000001  # «pptg» + номер: блокировка миграций базы app


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def upgrade(engine: Engine, revision: str = "head") -> None:
    with engine.begin() as connection:
        # блокировка до конца транзакции: параллельный старт реплик не гоняет миграции дважды
        connection.execute(select(func.pg_advisory_xact_lock(MIGRATION_LOCK)))
        command.upgrade(alembic_config(connection), revision)


def downgrade(engine: Engine, revision: str = "base") -> None:
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), revision)
