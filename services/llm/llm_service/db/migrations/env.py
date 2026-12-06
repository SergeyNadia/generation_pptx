"""Окружение Alembic для базы llm (соединение передаёт llm_service.db.migrate)."""

from alembic import context
from llm_service.db.models import Base
from sqlalchemy import Connection

config = context.config
target_metadata = Base.metadata


def run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        run(connection)
        return
    from llm_service.db.migrate import make_engine
    from llm_service.settings import Settings

    with make_engine(Settings()).begin() as conn:
        run(conn)


if context.is_offline_mode():
    raise SystemExit("Офлайн-режим Alembic не используется: миграции применяет сервис при старте")
run_online()
