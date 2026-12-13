"""Настройки сервиса llm (Core Engine) из окружения.

llm (карта уровня 1, блок 5) принимает задачи от backend (JWT backend, aud=llm), выполняет их
графом LangGraph или Deep Agent, вызывает модели через сервис models (models-lb) и инструменты
через mcp (mcp-lb) с JWT llm. Чекпоинты — в базе checkpoints, расход — в базе llm (роль
llm_user). Langfuse подключён к llm: трейсы, промпты, датасеты, оценки, метрики.
"""

import logging
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

log = logging.getLogger("pptxgen.llm.settings")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"

    # ── postgres: базы llm и checkpoints (роль llm_user) ──
    pg_host: str = "postgres"
    pg_port: int = 5432
    llm_db_user: str = "llm_user"
    llm_db_password: SecretStr = SecretStr("")
    llm_db_name: str = "llm"
    checkpoints_db_name: str = "checkpoints"

    # ── JWT между сервисами (Ed25519) ──
    # Закрытый ключ llm: им подписаны вызовы mcp и models.
    service_jwt_private_key: SecretStr = SecretStr("")
    # Кому можно вызывать /v1: «backend:<ключ>,worker:<ключ>». Пусто — закрыто для всех.
    trusted_service_keys: str = ""

    # ── сервисы за балансировщиками ──
    models_url: str = "http://models-lb:8200"
    models_timeout_s: float = 180.0
    mcp_url: str = "http://mcp-lb:8100"
    mcp_timeout_s: float = 300.0

    # ── лимиты задачи (раздел 4.2) ──
    max_budget_usd: Decimal = Decimal("5")  # потолок на запуск, даже если backend просит больше
    max_slides: int = 20
    job_timeout_s: int = 600
    recursion_limit_generate: int = 60
    recursion_limit_edit: int = 30
    json_retries: int = 2
    job_workers: int = 4  # одновременных задач в одной реплике llm
    agent_recursion_limit: int = 100  # шаги Deep Agent: вызов модели и инструментов

    # ── документы и RAG (раздел 5.2): стартовые значения, подбираются на датасете ──
    chunk_target_min: int = 300
    chunk_target_max: int = 400
    chunk_min_tokens: int = 80
    chunk_max_tokens: int = 512  # не больше лимита входа модели эмбеддингов
    quality_min_text_chars: int = 200
    allowed_languages: str = "ru,en"
    context_budget_tokens: int = 3500
    search_top_k: int = 20

    # ── langfuse cloud: трейсы, промпты, датасеты, оценки, метрики ──
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")
    prompt_cache_ttl_s: int = 60
    # Автоисправление промптов: кандидат переходит в production, если средняя оценка выросла
    # не меньше чем на min_gain и ни одна метрика не упала больше чем на max_drop.
    autofix_min_gain: float = 0.02
    autofix_max_drop: float = 0.05

    @property
    def allowed_language_set(self) -> frozenset[str]:
        return frozenset(x.strip().lower() for x in self.allowed_languages.split(",") if x.strip())

    def llm_db_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.llm_db_user,
            password=self.llm_db_password.get_secret_value(),
            host=self.pg_host,
            port=self.pg_port,
            database=self.llm_db_name,
        )

    def checkpoints_conninfo(self) -> str:
        """Строка подключения libpq для чекпойнтера LangGraph (база checkpoints)."""
        return make_conninfo(
            host=self.pg_host,
            port=self.pg_port,
            dbname=self.checkpoints_db_name,
            user=self.llm_db_user,
            password=self.llm_db_password.get_secret_value(),
            connect_timeout=5,
        )

    def check_secrets(self) -> list[str]:
        """Без закрытого ключа сервиса — отказ всегда: mcp и models не примут ни одного вызова."""
        if not self.service_jwt_private_key.get_secret_value():
            raise RuntimeError(
                "SERVICE_JWT_PRIVATE_KEY не задан: сгенерируйте ключи — "
                "uv run --package pptxgen-contracts python scripts/gen_service_keys.py"
            )
        weak = []
        password = self.llm_db_password.get_secret_value()
        if not password or password.startswith("change-me") or len(password) < 12:
            weak.append("LLM_DB_PASSWORD")
        if weak and self.env == "prod":
            raise RuntimeError(f"слабые секреты в prod: {', '.join(weak)}")
        if weak:
            log.warning("слабые секреты (допустимо только для разработки): %s", ", ".join(weak))
        return weak


@lru_cache
def get_settings() -> Settings:
    return Settings()
