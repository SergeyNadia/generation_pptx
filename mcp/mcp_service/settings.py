"""Настройки mcp-сервиса из окружения.

mcp — шлюз всех операций с LLM и инструментов (замечания преподавателя, п. 2, 3, 7, 8):
- принимает вызовы backend и worker (JWT, aud=mcp), права на каждую операцию спрашивает
  у backend (POST /internal/authz/check) и кэширует ответ;
- вызывает модели в llm через балансировщик llm-lb (JWT, aud=llm);
- ретривер и индексация Qdrant, антивирус, Docling, LibreOffice, банк картинок;
- Langfuse: промпты, датасеты, оценки, метрики, автоисправление промптов.
"""

import sys
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"

    # ── JWT между сервисами (Ed25519) ──
    # Закрытый ключ mcp: им подписаны вызовы llm и запросы прав у backend.
    service_jwt_private_key: SecretStr = SecretStr("")
    # Кому можно вызывать /mcp и /v1: «backend:<ключ>,worker:<ключ>». Пусто — закрыто для всех.
    trusted_service_keys: str = ""
    # Разрешённые заголовки Host (защита от DNS rebinding в транспорте MCP).
    mcp_allowed_hosts: str = "mcp:*,mcp-lb:*,localhost:*,127.0.0.1:*"

    # ── backend: источник прав (замечание п. 3) ──
    backend_url: str = "http://backend:8000"
    authz_timeout_s: float = 5.0
    authz_deny_ttl_s: int = 5  # отказ кэшируется коротко: выдали права — сразу видно

    # ── llm: сервис моделей за балансировщиком ──
    llm_url: str = "http://llm-lb:8200"
    llm_timeout_s: float = 180.0

    # ── кэш (Redis, пользователь mcp, префикс mcp:). Пусто — кэш в памяти процесса ──
    redis_url: SecretStr = SecretStr("")
    retrieve_cache_ttl_s: int = 600
    prompt_cache_ttl_s: int = 60

    # ── seaweedfs (S3): mcp читает и пишет файлы по ключу ──
    s3_endpoint: str = "http://seaweedfs:8333"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_bucket: str = "pptxgen"

    # ── qdrant: ключ знает только mcp ──
    qdrant_url: str = "http://qdrant:6333"
    qdrant_grpc_port: int = 6334
    qdrant_prefer_grpc: bool = True
    qdrant_api_key: SecretStr = SecretStr("")
    qdrant_collection: str = "chunks"
    # Размерности векторов; должны совпадать с моделями в llm (раздел 5.2).
    dense_dim: int = 1024
    colbert_dim: int = 128
    index_batch: int = 32  # чанков в одном запросе векторов к llm и одной записи в Qdrant

    # ── langfuse cloud: промпты, датасеты, оценки, метрики, автоисправление ──
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")
    # Автоисправление промптов: кандидат переходит в production, если средняя оценка выросла
    # не меньше чем на min_gain и ни одна метрика не упала больше чем на max_drop.
    autofix_min_gain: float = 0.02
    autofix_max_drop: float = 0.05
    autofix_budget_usd: Decimal = Decimal("0.50")

    # ── инструменты ──
    tool_timeout_s: float = 120.0
    # clamav — ClamAV (clamd в контейнере mcp); signature — только EICAR, для разработки без баз.
    antivirus_mode: Literal["clamav", "signature"] = "clamav"
    # /tmp в контейнере mcp — его личный tmpfs (read_only корень), а не общий каталог.
    clamd_address: str = "/tmp/clamav/clamd.sock"  # noqa: S108
    # Docling: интерпретатор с установленным Docling и каталог моделей (заполняется при сборке).
    docling_python: str = sys.executable
    docling_artifacts: str = "/opt/docling-models"
    max_pages: int = 300
    image_bank: Literal["unsplash", "pexels"] = "unsplash"
    image_bank_api_key: SecretStr = SecretStr("")
    image_bank_api_url: str = ""
    image_bank_allowed_hosts: str = "api.unsplash.com,images.unsplash.com"

    @property
    def allowed_hosts(self) -> list[str]:
        return [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
