"""Зависимости API: контейнер портов и текущий владелец (JWT или ключ сервиса, режим B)."""

import hmac
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.agent import AgentEngine, ModelFactory, llm_chat_model
from app.core.chunking import ChunkingConfig
from app.core.context import ContextBuilder
from app.core.edit_service import EditConfig, EditService
from app.core.finish import Finisher
from app.core.generation import GenerationConfig, Generator
from app.core.ingest import DocumentPipeline
from app.core.jobs import JobService
from app.core.ports import FileStore, JobRecord, ModelClient, Repository
from app.core.quality import QualityConfig
from app.core.runner import (
    RUNNABLE_SCENARIOS,
    InlineExecutor,
    JobExecutor,
    JobRunner,
    RunnerConfig,
)
from app.security.auth import InvalidTokenError, TokenClaims, decode_token
from app.security.gate import GateLimits
from app.security.ratelimit import RateLimiter
from app.settings import Settings


@dataclass
class Container:
    """Композиция порт → реализация (раздел 3.7). Для тестов собирается из фейков."""

    settings: Settings
    repo: Repository
    files: FileStore
    models: ModelClient
    checkpointer: Any = None  # PostgresSaver (база checkpoints); в тестах — InMemorySaver
    background: bool = False  # True — задачи в фоновых потоках, False — сразу (тесты)
    autostart: bool = True  # False — задачи остаются queued (тесты API без генерации)
    agent_model: ModelFactory | None = None  # модель Deep Agent; None — orchestrator через llm
    _executor: "JobExecutor | InlineExecutor | None" = field(default=None, init=False, repr=False)
    _login_limiter: RateLimiter | None = field(default=None, init=False, repr=False)

    @property
    def login_limiter(self) -> RateLimiter:
        if self._login_limiter is None:
            self._login_limiter = RateLimiter(
                self.settings.login_max_attempts, self.settings.login_window_s
            )
        return self._login_limiter

    @property
    def jobs(self) -> JobService:
        limits = GateLimits(
            max_files=self.settings.max_files, max_file_bytes=self.settings.max_file_bytes
        )
        return JobService(self.repo, self.files, self.models, limits, self.settings.budget_usd)

    @property
    def documents(self) -> DocumentPipeline:
        cfg = self.settings
        chunking = ChunkingConfig(
            target_min=cfg.chunk_target_min,
            target_max=cfg.chunk_target_max,
            min_tokens=cfg.chunk_min_tokens,
            max_tokens=cfg.chunk_max_tokens,
        )
        quality = QualityConfig(
            min_text_chars=cfg.quality_min_text_chars,
            allowed_languages=cfg.allowed_language_set,
        )
        return DocumentPipeline(self.repo, self.files, self.models, chunking, quality)

    @property
    def generator(self) -> Generator:
        cfg = self.settings
        config = GenerationConfig(
            max_slides=cfg.max_slides,
            json_retries=cfg.json_retries,
            allowed_link_hosts=cfg.allowed_link_host_set,
            template=Path(cfg.pptx_template) if cfg.pptx_template else None,
        )
        return Generator(self.repo, self.files, self.models, self.documents, self.context, config)

    def runner(self) -> JobRunner:
        config = RunnerConfig(
            recursion_limit=self.settings.recursion_limit_generate,
            job_timeout_s=self.settings.job_timeout_s,
            budget_usd=self.settings.budget_usd,
        )
        generator = self.generator
        model = self.agent_model or llm_chat_model(
            self.settings.llm_url, self.settings.llm_service_token.get_secret_value()
        )
        agent = AgentEngine(generator, model, self.settings.agent_recursion_limit)
        return JobRunner(
            self.repo,
            self.models,
            generator,
            config,
            self.checkpointer,
            agent,
            self.editor,
            Finisher(self.repo, self.files, self.models),
        )

    @property
    def editor(self) -> EditService:
        config = EditConfig(
            json_retries=self.settings.json_retries,
            max_slides=self.settings.max_slides,
            allowed_link_hosts=self.settings.allowed_link_host_set,
        )
        return EditService(self.repo, self.files, self.models, config)

    @property
    def executor(self) -> JobExecutor | InlineExecutor:
        if self._executor is None:
            self._executor = (
                JobExecutor(self.runner, self.settings.job_workers)
                if self.background
                else InlineExecutor(self.runner)
            )
        return self._executor

    def start_job(self, job: JobRecord) -> None:
        """Сценарии 1, 2 и 3 запускаются сразу после роутера (статус queued)."""
        if self.autostart and job.status == "queued" and job.scenario in RUNNABLE_SCENARIOS:
            self.executor.submit(job.owner_id, job.id)

    @property
    def context(self) -> ContextBuilder:
        return ContextBuilder(
            self.repo,
            self.models,
            budget_tokens=self.settings.context_budget_tokens,
            top_k=self.settings.search_top_k,
        )


def get_container(request: Request) -> Container:
    container: Container | None = request.app.state.container
    if container is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "сервис ещё не готов")
    return container


_bearer = HTTPBearer(auto_error=False)


def current_claims(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    container: Annotated[Container, Depends(get_container)],
) -> TokenClaims:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "нужна авторизация",
        headers={"WWW-Authenticate": "Bearer"},
    )
    api_key = request.headers.get(HEADER_API_KEY)
    if api_key is not None:
        return _service_claims(request, api_key, container, unauthorized)
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized
    try:
        return decode_token(
            credentials.credentials, container.settings.jwt_secret.get_secret_value()
        )
    except InvalidTokenError as error:
        raise unauthorized from error


HEADER_API_KEY = "x-api-key"
HEADER_OWNER = "x-owner-id"
SERVICE_OWNER = re.compile(r"^[A-Za-z0-9_-]{1,56}$")


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _service_claims(
    request: Request, api_key: str, container: Container, unauthorized: HTTPException
) -> TokenClaims:
    """Режим B: хозяин проекта ходит с ключом сервиса и сам передаёт owner_id своего пользователя.

    owner_id получает префикс `svc-`: пользователи сервиса не пересекаются с теми, кто
    зарегистрировался через /auth. Неверный ключ считается попыткой входа (лимит по адресу).
    """
    expected = container.settings.service_access_key.get_secret_value()
    limiter, address = container.login_limiter, f"ip:{client_address(request)}"
    wait = limiter.retry_after(address)
    if wait:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "слишком много попыток", {"Retry-After": str(wait)}
        )
    if not expected or not hmac.compare_digest(api_key.encode(), expected.encode()):
        limiter.hit(address)
        raise unauthorized
    owner = request.headers.get(HEADER_OWNER, "")
    if not SERVICE_OWNER.match(owner):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"{HEADER_OWNER}: [A-Za-z0-9_-], до 56 символов"
        )
    return TokenClaims(f"svc-{owner}", f"service:{owner}", datetime.now(UTC) + timedelta(minutes=5))


ContainerDep = Annotated[Container, Depends(get_container)]
ClaimsDep = Annotated[TokenClaims, Depends(current_claims)]
