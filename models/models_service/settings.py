"""Настройки сервиса models из окружения.

models — все модели проекта (карта уровня 1, блок 9): роли, балансировка деплойментов, ключи,
векторы, токенайзеры. Вызывает его только llm (JWT, iss=llm, aud=models); сам models внутри
системы никуда не ходит, базы у него нет. Роль модели — base_url, model, key (списки через
запятую — деплойменты). Пустой ключ роли = OPENROUTER_API_KEY.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    # Открытые ключи сервисов, которым можно вызывать /v1/*: «llm:<ключ>». Пусто — всё закрыто.
    trusted_service_keys: str = ""
    # Кэш эмбеддингов (Redis, пользователь models, префикс models:). Пусто — кэш в памяти.
    redis_url: SecretStr = SecretStr("")
    embed_cache_ttl_s: int = 30 * 24 * 3600

    # ── провайдер и роли ──
    llm_provider_mode: Literal["real", "fake"] = "fake"
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 2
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


@lru_cache
def get_settings() -> Settings:
    return Settings()
