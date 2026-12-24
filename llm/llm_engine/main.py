"""Точка входа сервиса llm (FastAPI) — Core Engine (карта уровня 1, блок 5).

Вызывает llm только backend (и его worker): JWT Ed25519, aud=llm.
- POST /v1/jobs (scope jobs): задача — поток событий NDJSON; контекст запуска (owner_id,
  run_id, job_id, бюджет) — из токена. Задача выполняется в потоке реплики (JOB_WORKERS на
  реплику; занято — 503 busy, worker backend вернёт задачу в очередь). Пока задача идёт, раз
  в 15 с приходит heartbeat, чтобы соединение через llm-lb не закрылось по таймауту.
- POST /v1/tools/scan_file (scope scan): антивирус загрузки до запуска задачи → mcp.
- GET /health: базы llm и checkpoints.

При старте сервис применяет миграции базы llm и setup чекпойнтера (база checkpoints) под
advisory-lock: реплики за llm-lb стартуют одновременно.
"""

import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pptxgen_contracts import (
    HealthResponse,
    ProtectedPath,
    ServiceJwtMiddleware,
    ServiceTokenSigner,
    ServiceTokenVerifier,
    claims_from_scope,
    parse_trusted_keys,
)
from pptxgen_contracts.engine_api import (
    SCOPE_JOBS,
    SCOPE_SCAN,
    JobEvent,
    JobRequest,
    RunInfo,
    ScanRequest,
    ScanResult,
)
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from llm_engine import __version__
from llm_engine.clients.mcp import McpClient
from llm_engine.clients.models import ModelsClient
from llm_engine.core.agent import models_chat_model
from llm_engine.core.prompt_store import PromptStore
from llm_engine.core.runner import JobRunner
from llm_engine.db.migrate import (
    make_checkpointer,
    make_engine,
    ping,
    ping_checkpoints,
    setup_checkpointer,
    upgrade,
)
from llm_engine.engine import build_runner
from llm_engine.gateway import Gateway
from llm_engine.langfuse_hub import Hub, LangfuseHub, MemoryHub
from llm_engine.ports import RunContext, ServiceError
from llm_engine.settings import Settings, get_settings
from llm_engine.tracing import LangfuseTracer, NoopTracer, Tracer
from llm_engine.usage import UsageStore

log = logging.getLogger("pptxgen.llm")
CALLERS = frozenset({"backend", "worker"})
HEARTBEAT_S = 15.0

HealthCheck = Callable[[], None]


@dataclass
class Engine:
    """Всё, что нужно для задач: runner, шлюз к models и mcp, лимит одновременных задач."""

    runner: JobRunner
    gateway: Gateway
    slots: threading.BoundedSemaphore
    running: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    checks: dict[str, HealthCheck] = field(default_factory=dict)
    closers: list[Callable[[], None]] = field(default_factory=list)


def make_tracer(settings: Settings) -> Tracer:
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public.get_secret_value() and secret.get_secret_value():
        return LangfuseTracer(
            public.get_secret_value(), secret.get_secret_value(), settings.langfuse_host
        )
    return NoopTracer()


def make_hub(settings: Settings) -> Hub:
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public.get_secret_value() and secret.get_secret_value():
        return LangfuseHub(
            public.get_secret_value(),
            secret.get_secret_value(),
            settings.langfuse_host,
            settings.prompt_cache_ttl_s,
        )
    return MemoryHub()


def make_signer(settings: Settings) -> ServiceTokenSigner:
    return ServiceTokenSigner("llm", settings.service_jwt_private_key.get_secret_value())


def make_verifier(settings: Settings) -> ServiceTokenVerifier:
    return ServiceTokenVerifier("llm", parse_trusted_keys(settings.trusted_service_keys))


def protected_paths() -> tuple[ProtectedPath, ...]:
    return (
        ProtectedPath("/v1/jobs", CALLERS, SCOPE_JOBS),
        ProtectedPath("/v1/tools", CALLERS, SCOPE_SCAN),
    )


def startup(settings: Settings, attempts: int = 30, delay_s: float = 2.0) -> Engine:
    """Миграции базы llm, чекпойнтер, клиенты models и mcp. Повторяет, пока поднимаются базы."""
    settings.check_secrets()
    for attempt in range(1, attempts + 1):
        try:
            db = make_engine(settings)
            upgrade(db)
            conninfo = settings.checkpoints_conninfo()
            setup_checkpointer(conninfo)
            checkpointer, pool = make_checkpointer(conninfo, max_size=settings.job_workers * 2)
        except Exception as error:
            if attempt == attempts:
                raise
            log.warning("старт: попытка %s не удалась (%s), повтор", attempt, type(error).__name__)
            time.sleep(delay_s)
            continue
        break
    signer = make_signer(settings)
    models = ModelsClient(settings.models_url, signer, settings.models_timeout_s)
    mcp = McpClient(settings.mcp_url, signer, settings.mcp_timeout_s)
    gateway = Gateway(models, mcp, UsageStore(db), make_tracer(settings), settings.max_budget_usd)
    prompts = PromptStore(make_hub(settings), ttl_s=settings.prompt_cache_ttl_s)
    factory = models_chat_model(gateway, signer, settings.models_url, settings.models_timeout_s)
    runner = build_runner(settings, gateway, prompts, checkpointer, factory)
    return Engine(
        runner=runner,
        gateway=gateway,
        slots=threading.BoundedSemaphore(settings.job_workers),
        checks={"postgres": lambda: ping(db), "checkpoints": lambda: ping_checkpoints(conninfo)},
        closers=[models.close, pool.close, db.dispose, gateway.tracer.flush],
    )


def run_context(request: Request) -> RunContext:
    """Контекст запуска из JWT backend: sub — владелец, ctx — run_id, job_id, бюджет."""
    claims = claims_from_scope(request.scope)
    if claims is None:
        raise HTTPException(401, "нужен токен сервиса")
    ctx = claims.context
    try:
        info = RunInfo(
            owner_id=claims.subject,
            run_id=str(ctx.get("run_id", "")),
            job_id=str(ctx.get("job_id", "")),
            budget_usd=Decimal(str(ctx.get("budget_usd", "0"))),
            step=str(ctx.get("step", ""))[:120],
        )
        return RunContext(
            info.owner_id,
            uuid.UUID(info.run_id),
            uuid.UUID(info.job_id),
            info.budget_usd,
            info.step,
        )
    except (ValidationError, ArithmeticError, ValueError) as error:
        raise HTTPException(
            400, "в токене нет контекста запуска (run_id, job_id, бюджет)"
        ) from error


def _line(event: JobEvent) -> bytes:
    text: str = event.model_dump_json(exclude_none=True)
    return (text + "\n").encode()


def create_app(
    settings: Settings | None = None,
    *,
    run_startup: bool = True,
    engine: Engine | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    # свои логгеры pptxgen.* — в stdout контейнера (uvicorn настраивает только свои)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if run_startup:
            app.state.engine = await run_in_threadpool(startup, settings)
        try:
            yield
        finally:
            current: Engine | None = app.state.engine
            if run_startup and current is not None:
                for close in current.closers:
                    try:
                        close()
                    except Exception as error:
                        log.warning("закрытие: %s", type(error).__name__)

    app = FastAPI(title="pptxgen llm", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.add_middleware(
        ServiceJwtMiddleware, verifier=make_verifier(settings), protected=protected_paths()
    )

    def current(request: Request) -> Engine:
        found: Engine | None = request.app.state.engine
        if found is None:
            raise HTTPException(503, "сервис ещё не готов")
        return found

    @app.exception_handler(ServiceError)
    async def service_error(_: Request, error: ServiceError) -> JSONResponse:
        return JSONResponse(
            {"code": error.code, "message": error.message}, status_code=error.status or 502
        )

    @app.post("/v1/jobs", tags=["jobs"])
    def run_job(body: JobRequest, request: Request) -> StreamingResponse:
        ctx = run_context(request)
        found = current(request)
        job = str(ctx.job_id)
        with found.lock:
            if job in found.running:
                raise HTTPException(409, "задача уже выполняется в этой реплике")
            if not found.slots.acquire(blocking=False):
                return JSONResponse(  # type: ignore[return-value]
                    {"code": "busy", "message": "все слоты задач заняты"},
                    status_code=503,
                    headers={"Retry-After": "5"},
                )
            found.running.add(job)
        events: queue.Queue[JobEvent | None] = queue.Queue()

        def work() -> None:
            try:
                found.runner.run(ctx.at("run"), body, events.put)
            finally:
                events.put(None)
                with found.lock:
                    found.running.discard(job)
                found.slots.release()

        threading.Thread(target=work, name=f"job-{job}", daemon=True).start()

        def stream() -> Iterator[bytes]:
            while True:
                try:
                    event = events.get(timeout=HEARTBEAT_S)
                except queue.Empty:
                    yield _line(JobEvent(type="status", stage="heartbeat"))
                    continue
                if event is None:
                    return
                yield _line(event)

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    @app.post("/v1/tools/scan_file", tags=["tools"])
    def scan_file(body: ScanRequest, request: Request) -> ScanResult:
        claims = claims_from_scope(request.scope)
        if claims is None:
            raise HTTPException(401, "нужен токен сервиса")
        ctx_data: dict[str, Any] = claims.context
        try:
            job_id = uuid.UUID(str(ctx_data.get("job_id", "")))
        except ValueError as error:
            raise HTTPException(400, "в токене нет job_id") from error
        run_id = ctx_data.get("run_id")
        ctx = RunContext(
            claims.subject,
            uuid.UUID(str(run_id)) if run_id else job_id,
            job_id,
            Decimal(0),
            "scan_file",
        )
        answer = current(request).gateway.call_tool(ctx, "scan_file", {"key": body.key})
        return ScanResult.model_validate(answer)

    @app.get("/health", response_model=HealthResponse, tags=["service"])
    def health(response: Response) -> HealthResponse:
        found: Engine | None = app.state.engine
        if found is None:
            response.status_code = 503
            return HealthResponse(
                status="fail", service="llm", version=__version__, checks={"ready": "no"}
            )
        checks: dict[str, str] = {}
        for name, check in found.checks.items():
            try:
                check()
                checks[name] = "ok"
            except Exception as error:
                checks[name] = f"fail: {type(error).__name__}"
        ok = all(v == "ok" for v in checks.values())
        checks["slots_free"] = str(found.slots._value)
        if not ok:
            response.status_code = 503
        return HealthResponse(
            status="ok" if ok else "fail", service="llm", version=__version__, checks=checks
        )

    return app


def dump_events(lines: list[bytes]) -> list[dict[str, Any]]:
    """Разбор потока NDJSON (для тестов и клиента backend)."""
    return [json.loads(line) for line in lines if line.strip()]


app = create_app()
