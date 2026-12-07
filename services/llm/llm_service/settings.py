"""Настройки llm-сервиса из окружения.

llm — сервис моделей (замечание п. 6): роли, балансировка деплойментов, векторы, бюджет и учёт,
трейсы генераций. Вызывает его только mcp (JWT, iss=mcp, aud=llm); сам llm никуда внутри
системы не ходит. Роль модели — base_url, model, key (списки через запятую — деплойменты).
Пустой ключ роли = OPENROUTER_API_KEY.
"""

from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    # Открытые ключи сервисов, которым можно вызывать /v1/*: «mcp:<ключ>». Пусто — всё закрыто.
    trusted_service_keys: str = ""
    # Кэш эмбеддингов (Redis, пользователь llm, префикс llm:). Пусто — кэш в памяти процесса.
    redis_url: SecretStr = SecretStr("")
    embed_cache_ttl_s: int = 30 * 24 * 3600

    # ── postgres: только база llm (роль llm_user) ──
    pg_host: str = "postgres"
    pg_port: int = 5432
    llm_db_user: str = "llm_user"
    llm_db_password: SecretStr = SecretStr("")
    llm_db_name: str = "llm"

    # ── провайдер и роли ──
    llm_provider_mode: Literal["real", "fake"] = "fake"
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 2
    max_budget_usd: Decimal = Decimal("5")  # потолок на запуск, даже если просят больше
    # Балансировка деплойментов роли: пауза после 429/5xx/таймаута, удваивается до предела.
    deployment_cooldown_s: float = 15.0
    deployment_max_cooldown_s: float = 300.0
    openrouter_api_key: SecretStr = SecretStr("")
    orchestrator_base_url: str = "https://openrouter.ai/api/v1"
    orchestrator_model: str = ""
    orchestrator_api_key: SecretStr = SecretStr("")
    orchestrator_weights: str = ""
    slide_writer_base_url: str = "https://openrouter.ai/api/v1"
    slide_writer_model: str = ""
    slide_writer_api_key: SecretStr = SecretStr("")
    slide_writer_weights: str = ""
    embeddings_base_url: str = "https://openrouter.ai/api/v1"
    embeddings_model: str = ""
    embeddings_api_key: SecretStr = SecretStr("")
    embeddings_weights: str = ""
    judge_base_url: str = "https://openrouter.ai/api/v1"
    judge_model: str = ""
    judge_api_key: SecretStr = SecretStr("")
    judge_weights: str = ""

    # ── векторы и поиск (раздел 5.2); размерности обязаны совпадать с коллекцией в mcp ──
    dense_dim: int = 1024
    colbert_dim: int = 128
    colbert_model: str = "lightonai/mLateOn"  # apache-2.0, мультиязычная, токен-вектор 128
    fastembed_cache: str = "/opt/fastembed"  # модели скачиваются при сборке образа
    embed_batch: int = 32  # текстов в одном запросе к модели эмбеддингов

    # ── langfuse cloud: трейсы генераций (промпты, датасеты и оценки ведёт mcp) ──
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")

    def llm_db_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.llm_db_user,
            password=self.llm_db_password.get_secret_value(),
            host=self.pg_host,
            port=self.pg_port,
            database=self.llm_db_name,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
