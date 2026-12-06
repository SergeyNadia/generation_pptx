"""Настройки llm-сервиса из окружения.

Роль модели — тройка base_url, model, key (раздел 3.4). Пустой ключ роли = OPENROUTER_API_KEY.
Смена провайдера или модели меняет только переменные окружения, код и backend не трогаются.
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
    # Токен, которым backend подписывает вызовы /v1/* (раздел 3.4). Пустой — всё закрыто.
    llm_service_token: SecretStr = SecretStr("")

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
    max_budget_usd: Decimal = Decimal("5")  # потолок на запуск, даже если backend просит больше
    openrouter_api_key: SecretStr = SecretStr("")
    orchestrator_base_url: str = "https://openrouter.ai/api/v1"
    orchestrator_model: str = ""
    orchestrator_api_key: SecretStr = SecretStr("")
    slide_writer_base_url: str = "https://openrouter.ai/api/v1"
    slide_writer_model: str = ""
    slide_writer_api_key: SecretStr = SecretStr("")
    embeddings_base_url: str = "https://openrouter.ai/api/v1"
    embeddings_model: str = ""
    embeddings_api_key: SecretStr = SecretStr("")
    judge_base_url: str = "https://openrouter.ai/api/v1"
    judge_model: str = ""
    judge_api_key: SecretStr = SecretStr("")

    # ── векторы и поиск (раздел 5.2); размерности обязаны совпадать с коллекцией в mcp ──
    dense_dim: int = 1024
    colbert_dim: int = 128
    colbert_model: str = "lightonai/mLateOn"  # apache-2.0, мультиязычная, токен-вектор 128
    fastembed_cache: str = "/opt/fastembed"  # модели скачиваются при сборке образа
    embed_batch: int = 32  # текстов в одном запросе к модели эмбеддингов
    mcp_max_payload_bytes: int = 3_000_000  # пачка index_chunks; у mcp лимит тела 4 МБ

    # ── langfuse cloud (ключи знает только llm) ──
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")

    # ── mcp (llm — его единственный клиент) ──
    mcp_url: str = "http://mcp:8100/mcp"
    mcp_service_token: SecretStr = SecretStr("")
    mcp_timeout_s: float = 180.0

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
