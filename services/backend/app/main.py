"""Точка входа backend (FastAPI).

Связи backend (замечания преподавателя): frontend → backend (через api-lb); backend → mcp
(все операции с моделями и инструментами, JWT); mcp → backend /internal/authz/check (права);
backend → Postgres, SeaweedFS, Redis (очередь задач, общий лимит входа). Задачи выполняет
сервис worker (тот же образ, `python -m app.worker`), API только ставит их в очередь.

При старте сервис сам готовит данные (раздел 7.1): миграции базы app, таблицы чекпойнтера
LangGraph в базе checkpoints, бакет в SeaweedFS, группа потребителей очереди. /health
проверяет зависимости и отвечает 503, если хоть одна недоступна.
"""

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pptxgen_contracts import (
    HealthResponse,
    ProtectedPath,
    ServiceJwtMiddleware,
    ServiceTokenSigner,
    ServiceTokenVerifier,
    parse_trusted_keys,
)
from pptxgen_contracts.gateway_api import SCOPE_AUTHZ
from sqlalchemy import Engine
from starlette.concurrency import run_in_threadpool

from app import __version__
from app.adapters.mcp_client import McpModelClient
from app.adapters.s3_filestore import S3FileStore
from app.adapters.sql_repository import SqlRepository
from app.api.deps import Container
from app.api.internal import router as internal_router
from app.api.models import ErrorDetail, ErrorOut
from app.api.routes import router
from app.core.jobs import ConflictError, EmptyRequestError, TextTooLongError
from app.core.ports import (
    AlreadyExistsError,
    BudgetExceededError,
    ModelServiceError,
    NotFoundError,
)
from app.core.queue import QueueFullError, RedisJobQueue
from app.db.engine import make_engine, ping
from app.db.migrate import ping_checkpoints, setup_checkpointer, upgrade
from app.security.gate import GateError
from app.security.ratelimit import RedisRateLimiter
from app.settings import Settings, get_settings

log = logging.getLogger("pptxgen.backend")

HealthCheck = Callable[[], None]


@dataclass
class Resources:
    engine: Engine | None = None
    filestore: S3FileStore | None = None
    checks: dict[str, HealthCheck] = field(default_factory=dict)
    conninfo: str = ""
    checkpointer: Any = None
    pool: Any = None
    queue: RedisJobQueue | None = None


def make_checkpointer(conninfo: str) -> tuple[Any, Any]:
    """PostgresSaver на пуле соединений (задачи идут в нескольких потоках).

    Параметры соединения — как в документации langgraph-checkpoint-postgres 3.x:
    autocommit, prepare_threshold=0, dict_row. [Проверено] интеграционным тестом.
    """
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    pool: ConnectionPool[Any] = ConnectionPool(
        conninfo,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    return PostgresSaver(pool), pool


def make_filestore(settings: Settings) -> S3FileStore:
    return S3FileStore(
        endpoint=settings.s3_endpoint,
        access_key=settings.s3_access_key.get_secret_value(),
        secret_key=settings.s3_secret_key.get_secret_value(),
        bucket=settings.s3_bucket,
        region=settings.s3_region,
    )


def startup(settings: Settings, attempts: int = 30, delay_s: float = 2.0) -> Resources:
    """Миграции, чекпойнтер, бакет. Повторяет попытки, пока зависимости поднимаются."""
    for attempt in range(1, attempts + 1):
        try:
            engine = make_engine(settings)
            upgrade(engine)
            conninfo = settings.checkpoints_conninfo()
            setup_checkpointer(conninfo)
            filestore = make_filestore(settings)
            filestore.ensure_bucket()
        except Exception as error:
            if attempt == attempts:
                raise
            log.warning("старт: попытка %s не удалась (%s), повтор", attempt, type(error).__name__)
            time.sleep(delay_s)
            continue
        resources = _resources(engine, conninfo, filestore)
        resources.checkpointer, resources.pool = make_checkpointer(conninfo)
        redis_url = settings.redis_url.get_secret_value()
        if redis_url:
            resources.queue = make_queue(settings, redis_url)
            resources.queue.ensure_group()
            resources.checks["redis"] = resources.queue.ping
        return resources
    raise RuntimeError("недостижимо")


def _resources(engine: Engine, conninfo: str, filestore: S3FileStore) -> Resources:
    checks: dict[str, HealthCheck] = {
        "postgres": lambda: ping(engine),
        "checkpoints": lambda: ping_checkpoints(conninfo),
        "s3": filestore.ping,
    }
    return Resources(engine=engine, filestore=filestore, checks=checks, conninfo=conninfo)


def make_queue(settings: Settings, redis_url: str) -> RedisJobQueue:
    return RedisJobQueue.from_url(
        redis_url,
        max_length=settings.queue_max_length,
        visibility_s=settings.job_visibility_s,
        max_deliveries=settings.job_max_deliveries,
    )


def make_models(settings: Settings) -> McpModelClient:
    signer = ServiceTokenSigner(
        settings.service_id, settings.service_jwt_private_key.get_secret_value()
    )
    return McpModelClient(settings.mcp_url, signer, settings.mcp_timeout_s)


def production_container(settings: Settings, resources: Resources) -> Container:
    if resources.engine is None or resources.filestore is None:
        raise RuntimeError("ресурсы не инициализированы")
    limiter = None
    if resources.queue is not None:
        limiter = RedisRateLimiter(
            resources.queue.redis, settings.login_max_attempts, settings.login_window_s
        )
    return Container(
        settings,
        SqlRepository(resources.engine),
        resources.filestore,
        make_models(settings),
        checkpointer=resources.checkpointer,
        background=resources.queue is None,
        queue=resources.queue,
        limiter=limiter,
    )


def make_verifier(settings: Settings) -> ServiceTokenVerifier:
    return ServiceTokenVerifier("backend", parse_trusted_keys(settings.trusted_service_keys))


def _error(
    status_code: int, code: str, message: str, details: list[ErrorDetail] | None = None
) -> JSONResponse:
    body = ErrorOut(code=code, message=message, details=details or [])
    return JSONResponse(body.model_dump(), status_code=status_code)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GateError)
    async def gate_error(_: Request, error: GateError) -> JSONResponse:
        details = [
            ErrorDetail(filename=r.filename, code=r.code, message=r.message)
            for r in error.rejections
        ]
        return _error(422, "gate_rejected", "Файлы не прошли проверку безопасности", details)

    @app.exception_handler(EmptyRequestError)
    async def empty_request(_: Request, error: EmptyRequestError) -> JSONResponse:
        return _error(400, "empty_request", str(error))

    @app.exception_handler(TextTooLongError)
    async def text_too_long(_: Request, error: TextTooLongError) -> JSONResponse:
        return _error(422, "text_too_long", str(error))

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, __: NotFoundError) -> JSONResponse:
        return _error(404, "not_found", "не найдено")

    @app.exception_handler(ConflictError)
    async def conflict(_: Request, error: ConflictError) -> JSONResponse:
        return _error(409, "conflict", str(error))

    @app.exception_handler(AlreadyExistsError)
    async def exists(_: Request, error: AlreadyExistsError) -> JSONResponse:
        return _error(409, "already_exists", str(error))

    @app.exception_handler(BudgetExceededError)
    async def budget(_: Request, error: BudgetExceededError) -> JSONResponse:
        return _error(402, "budget_exceeded", str(error))

    @app.exception_handler(ModelServiceError)
    async def model_service(_: Request, error: ModelServiceError) -> JSONResponse:
        log.warning("mcp: %s", error)
        return _error(503, error.code, "сервис моделей недоступен, повторите позже")

    @app.exception_handler(QueueFullError)
    async def queue_full(_: Request, error: QueueFullError) -> JSONResponse:
        response = _error(503, "queue_full", "очередь задач переполнена, задача запустится позже")
        response.headers["Retry-After"] = "30"
        return response


def install_body_limit(app: FastAPI, max_bytes: int) -> None:
    """POST /jobs: тело больше лимита отклоняется до разбора multipart (413), без длины — 411."""

    @app.middleware("http")
    async def body_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method == "POST" and request.url.path == "/jobs":
            length = request.headers.get("content-length")
            if length is None:
                return _error(411, "length_required", "нужен заголовок Content-Length")
            if not length.isdigit() or int(length) > max_bytes:
                return _error(413, "request_too_large", "запрос больше допустимого размера")
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response


def create_app(
    settings: Settings | None = None,
    *,
    run_startup: bool = True,
    container: Container | None = None,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resources = Resources()
        if run_startup:
            settings.check_secrets()
            resources = await run_in_threadpool(startup, settings)
            app.state.container = production_container(settings, resources)
        app.state.resources = resources
        try:
            yield
        finally:
            current: Container | None = app.state.container
            shutdown = getattr(current.queue, "shutdown", None) if current else None
            if callable(shutdown):
                shutdown()
            if resources.pool is not None:
                resources.pool.close()
            if resources.engine is not None:
                resources.engine.dispose()

    app = FastAPI(title="pptxgen backend", version=__version__, lifespan=lifespan)
    app.state.resources = Resources()
    app.state.container = container
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )
    install_body_limit(app, settings.max_request_bytes)
    install_error_handlers(app)
    app.add_middleware(
        ServiceJwtMiddleware,
        verifier=make_verifier(settings),
        protected=(ProtectedPath("/internal", frozenset({"mcp"}), SCOPE_AUTHZ),),
    )
    app.include_router(router)
    app.include_router(internal_router)

    @app.get("/health", response_model=HealthResponse, tags=["service"])
    def health(response: Response) -> HealthResponse:
        checks: dict[str, str] = {}
        for name, check in app.state.resources.checks.items():
            try:
                check()
                checks[name] = "ok"
            except Exception as error:
                checks[name] = f"fail: {type(error).__name__}"
        ok = all(value == "ok" for value in checks.values())
        if not ok:
            response.status_code = 503
        return HealthResponse(
            status="ok" if ok else "fail", service="backend", version=__version__, checks=checks
        )

    return app


app = create_app()
