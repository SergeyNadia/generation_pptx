"""Окружение Alembic для базы app.

Сервис передаёт готовое соединение через config.attributes["connection"] (app.db.migrate).
Для разработчика работает и CLI: `cd services/backend && uv run alembic revision --autogenerate`,
тогда адрес базы собирается из переменных окружения (PG_HOST, APP_DB_PASSWORD, ...).
"""

import app.db.models  # noqa: F401 — регистрирует таблицы в метаданных
from alembic import context
from app.db.base import Base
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
    from app.db.engine import make_engine
    from app.settings import Settings

    engine = make_engine(Settings())
    with engine.begin() as conn:
        run(conn)


if context.is_offline_mode():
    raise SystemExit("Офлайн-режим Alembic не используется: миграции применяет сервис при старте")
run_online()
