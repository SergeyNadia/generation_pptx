"""Подключение к базе app."""

from sqlalchemy import Engine, create_engine, literal, select

from app.settings import Settings


def make_engine(settings: Settings) -> Engine:
    return create_engine(
        settings.app_db_url(),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": 5},
    )


def ping(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(select(literal(1)))
