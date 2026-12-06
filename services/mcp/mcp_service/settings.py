"""Настройки mcp-сервиса из окружения."""

import sys
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    # Токен, которым llm подписывает MCP-запросы. Пустой — /mcp закрыт для всех.
    mcp_service_token: SecretStr = SecretStr("")
    # Разрешённые заголовки Host (защита от DNS rebinding в транспорте MCP).
    mcp_allowed_hosts: str = "mcp:*,localhost:*,127.0.0.1:*"

    # ── seaweedfs (S3): mcp читает и пишет файлы по ключу для llm ──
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
