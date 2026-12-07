"""Настройки backend из окружения (переменные задаёт docker-compose.yml из единого .env).

Адреса баз собираются из частей с экранированием: пароль со спецсимволами не ломает URL.
Слабые секреты (change-me, короткие) в prod не допускаются, в dev — предупреждение.
"""

import logging
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

log = logging.getLogger("pptxgen.backend.settings")

PLACEHOLDER_SECRETS = {"", "change-me", "changeme", "secret", "password"}
MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"

    # ── postgres: базы app и checkpoints (роль app_user) ──
    pg_host: str = "postgres"
    pg_port: int = 5432
    app_db_user: str = "app_user"
    app_db_password: SecretStr = SecretStr("")
    app_db_name: str = "app"
    checkpoints_db_name: str = "checkpoints"

    # ── seaweedfs (S3 API): только внутренний адрес; браузер получает файлы от backend ──
    s3_endpoint: str = "http://seaweedfs:8333"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_bucket: str = "pptxgen"
    s3_region: str = "us-east-1"

    # ── mcp: шлюз всех операций с моделями и инструментами (backend → mcp → llm) ──
    mcp_url: str = "http://mcp-lb:8100"
    mcp_timeout_s: float = 300.0

    # ── JWT между сервисами (Ed25519) ──
    service_id: Literal["backend", "worker"] = "backend"  # от чьего имени подписываем вызовы
    service_jwt_private_key: SecretStr = SecretStr("")
    # Кому можно в /internal (запрос прав): «mcp:<открытый ключ>». Пусто — закрыто для всех.
    trusted_service_keys: str = ""
    authz_ttl_s: int = 30  # сколько mcp может кэшировать разрешение

    # ── redis: очередь задач и общий лимит попыток входа (пусто — всё в процессе) ──
    redis_url: SecretStr = SecretStr("")
    queue_max_length: int = 1000  # больше задач в очереди — 503 с Retry-After
    job_visibility_s: int = 900  # без ACK дольше — задачу забирает другой воркер
    job_max_deliveries: int = 3

    # ── API, авторизация ──
    jwt_secret: SecretStr = SecretStr("")
    jwt_ttl_min: int = 60
    auth_registration: bool = True
    cors_origins: str = "http://localhost:3000"
    # режим B (раздел 10.3): сервис рядом с проектом, X-Api-Key + X-Owner-Id; пусто — выключен
    service_access_key: SecretStr = SecretStr("")
    # перебор паролей: попыток входа на логин и на адрес за окно, затем 429
    login_max_attempts: int = 10
    login_window_s: int = 300

    # ── лимиты (ТЗ) ──
    budget_usd: Decimal = Decimal("0.20")
    max_slides: int = 20
    max_files: int = 10
    max_file_mb: int = 20
    job_timeout_s: int = 600
    recursion_limit_generate: int = 60
    recursion_limit_edit: int = 30
    json_retries: int = 2

    # ── документы и RAG (раздел 5.2): стартовые значения, подбираются на датасете ──
    chunk_target_min: int = 300
    chunk_target_max: int = 400
    chunk_min_tokens: int = 80
    chunk_max_tokens: int = 512  # не больше лимита входа модели эмбеддингов
    quality_min_text_chars: int = 200
    allowed_languages: str = "ru,en"
    context_budget_tokens: int = 3500
    search_top_k: int = 20

    # ── генерация (раздел 5.3) ──
    allowed_link_hosts: str = ""  # белый список хостов ссылок в тексте слайдов, через запятую
    pptx_template: str = ""  # путь к шаблону .pptx; пусто — встроенный шаблон python-pptx
    job_workers: int = 2  # одновременно выполняемых задач в одном воркере (потоки)
    core_engine: Literal["graph", "agent"] = "graph"  # режим по умолчанию (этап 7b)
    agent_recursion_limit: int = 100  # шаги Deep Agent: вызов модели и инструментов

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024

    @property
    def max_request_bytes(self) -> int:
        """Верхняя граница тела multipart-запроса: все файлы плюс запас на поля и заголовки."""
        return self.max_files * self.max_file_bytes + 1024 * 1024

    @property
    def allowed_language_set(self) -> frozenset[str]:
        return frozenset(x.strip().lower() for x in self.allowed_languages.split(",") if x.strip())

    @property
    def allowed_link_host_set(self) -> frozenset[str]:
        return frozenset(
            x.strip().lower().rstrip(".") for x in self.allowed_link_hosts.split(",") if x.strip()
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def app_db_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.app_db_user,
            password=self.app_db_password.get_secret_value(),
            host=self.pg_host,
            port=self.pg_port,
            database=self.app_db_name,
        )

    def checkpoints_conninfo(self) -> str:
        """Строка подключения libpq для чекпойнтера LangGraph (база checkpoints)."""
        return make_conninfo(
            host=self.pg_host,
            port=self.pg_port,
            dbname=self.checkpoints_db_name,
            user=self.app_db_user,
            password=self.app_db_password.get_secret_value(),
        )

    def weak_secrets(self, issues_tokens: bool = True) -> list[str]:
        secrets = {
            "APP_DB_PASSWORD": self.app_db_password,
            "S3_ACCESS_KEY": self.s3_access_key,
            "S3_SECRET_KEY": self.s3_secret_key,
        }
        weak = [name for name, value in secrets.items() if _is_placeholder(value)]
        jwt_value = self.jwt_secret.get_secret_value()
        if issues_tokens and (
            _is_placeholder(self.jwt_secret) or len(jwt_value) < MIN_JWT_SECRET_LENGTH
        ):
            weak.insert(0, "JWT_SECRET")
        api_key = self.service_access_key.get_secret_value()
        if api_key and (_is_placeholder(self.service_access_key) or len(api_key) < 32):
            weak.append("SERVICE_ACCESS_KEY")
        return weak

    def check_secrets(self, issues_tokens: bool = True) -> list[str]:
        """prod: отказ при слабых секретах, dev/test: предупреждение.

        Пустой JWT_SECRET у API — отказ всегда (воркер токены пользователей не выдаёт).
        Без закрытого ключа сервиса — отказ всегда: mcp не примет ни одного вызова.
        """
        if issues_tokens and not self.jwt_secret.get_secret_value():
            raise RuntimeError("JWT_SECRET не задан: без него токены можно подделать")
        if not self.service_jwt_private_key.get_secret_value():
            raise RuntimeError(
                "SERVICE_JWT_PRIVATE_KEY не задан: сгенерируйте ключи — "
                "python scripts/gen_service_keys.py"
            )
        weak = self.weak_secrets(issues_tokens)
        if weak and self.env == "prod":
            raise RuntimeError(f"слабые секреты в prod: {', '.join(weak)}")
        if weak:
            log.warning("слабые секреты (допустимо только для разработки): %s", ", ".join(weak))
        return weak


def _is_placeholder(value: SecretStr) -> bool:
    return value.get_secret_value().strip().lower() in PLACEHOLDER_SECRETS


@lru_cache
def get_settings() -> Settings:
    return Settings()
