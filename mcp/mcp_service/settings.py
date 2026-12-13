"""Настройки mcp-сервиса из окружения.

mcp — инструменты (карта уровня 1, блок 4):
- принимает вызовы только от llm (JWT, aud=mcp), доступ к каждой операции спрашивает
  у backend (POST /internal/authz/check) и кэширует ответ;
- scan_file (ClamAV), parse_document (Docling, OCR), render_preview (LibreOffice),
  build_pptx, inspect_pptx, edit_pptx, check_pptx (python-pptx), find_image (банк картинок);
- Retriever: индексация и поиск в Qdrant по векторам, которые прислал llm.
Модели mcp не вызывает.
"""

import sys
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"

    # ── JWT между сервисами (Ed25519) ──
    # Закрытый ключ mcp: им подписаны запросы прав у backend.
    service_jwt_private_key: SecretStr = SecretStr("")
    # Кому можно вызывать /mcp: «llm:<ключ>». Пусто — закрыто для всех.
    trusted_service_keys: str = ""
    # Разрешённые заголовки Host (защита от DNS rebinding в транспорте MCP).
    mcp_allowed_hosts: str = "mcp:*,mcp-lb:*,localhost:*,127.0.0.1:*"

    # ── backend: источник прав (схема 3.4) ──
    backend_url: str = "http://backend:8000"
    authz_timeout_s: float = 5.0
    authz_deny_ttl_s: int = 5  # отказ кэшируется коротко: выдали права — сразу видно

    # ── кэш (Redis, пользователь mcp, префикс mcp:). Пусто — кэш в памяти процесса ──
    redis_url: SecretStr = SecretStr("")
    retrieve_cache_ttl_s: int = 600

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
    # Размерности векторов; должны совпадать с моделями в models (раздел 5.2).
    dense_dim: int = 1024
    colbert_dim: int = 128

    # ── сборка и правка .pptx (python-pptx) ──
    max_slides: int = 20
    # Домены, на которые можно ставить ссылки в .pptx; остальные ссылки удаляются.
    allowed_link_hosts: str = ""
    pptx_template: str = ""  # свой шаблон .pptx; пусто — встроенный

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
    def link_hosts(self) -> frozenset[str]:
        return frozenset(
            h.strip().lower().rstrip(".") for h in self.allowed_link_hosts.split(",") if h.strip()
        )

    @property
    def allowed_hosts(self) -> list[str]:
        return [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
