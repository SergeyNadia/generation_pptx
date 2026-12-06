"""Точка входа llm-сервиса (FastAPI) — хаб моделей, инструментов, поиска, учёта и трейсов.

Вызовы /v1/* делает только backend (токен LLM_SERVICE_TOKEN). При старте сервис применяет
миграции базы llm, проверяет роли у провайдера (контекст, tool calling, structured output)
и загружает локальные модели векторов (ColBERT, при EMBEDDINGS_BASE_URL=local — dense).
/health: 503 при недоступной базе; роли и модели, не прошедшие проверку, дают degraded.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pptxgen_contracts import HealthResponse, ServiceTokenMiddleware
from pptxgen_contracts.llm_api import (
    HEADER_BUDGET_USD,
    HEADER_OWNER_ID,
    HEADER_RUN_ID,
    HEADER_STEP,
    ChatRequest,
    ChatResponse,
    CountResponse,
    DatasetRequest,
    EmbedRequest,
    EmbedResponse,
    ErrorBody,
    IndexRequest,
    IndexResponse,
    RunInfo,
    ScoresRequest,
    SearchRequest,
    SearchResponse,
    TokensRequest,
    TokensResponse,
    ToolCall,
    ToolRequest,
    ToolResponse,
    Usage,
    UsageSummary,
)
from pydantic import ValidationError
from sqlalchemy import Engine
from starlette.concurrency import run_in_threadpool

from llm_service import __version__
from llm_service.db.migrate import make_engine, ping, upgrade
from llm_service.provider import FakeProvider, HttpProvider, Provider, ProviderError, ProviderResult
from llm_service.roles import RoleConfig, build_roles, capability_problems
from llm_service.service import LlmService, ServiceError
from llm_service.settings import Settings, get_settings
from llm_service.tools import McpToolCaller, ToolCaller, ToolError
from llm_service.tracing import LangfuseTracer, NoopTracer, Score, Tracer
from llm_service.usage import UsageStore
from llm_service.vectors import Encoders, ProviderDense, make_encoders

log = logging.getLogger("pptxgen.llm")

HealthCheck = Callable[[], None]


@dataclass
class Resources:
    engine: Engine | None = None
    checks: dict[str, HealthCheck] = field(default_factory=dict)
    role_status: dict[str, str] = field(default_factory=dict)
    vector_status: dict[str, str] = field(default_factory=dict)


def load_encoders(
    settings: Settings, roles: dict[str, RoleConfig]
) -> tuple[Encoders, dict[str, str]]:
    return make_encoders(
        settings.llm_provider_mode,
        roles["embeddings"],
        settings.dense_dim,
        settings.colbert_dim,
        settings.colbert_model,
        settings.fastembed_cache or None,
        settings.llm_timeout_s,
    )


def startup(settings: Settings, attempts: int = 30, delay_s: float = 2.0) -> Engine:
    for attempt in range(1, attempts + 1):
        try:
            engine = make_engine(settings)
            upgrade(engine)
        except Exception as error:
            if attempt == attempts:
                raise
            log.warning("старт: попытка %s не удалась (%s), повтор", attempt, type(error).__name__)
            time.sleep(delay_s)
            continue
        return engine
    raise RuntimeError("недостижимо")


async def check_roles(
    settings: Settings, roles: dict[str, RoleConfig], provider: Provider
) -> dict[str, str]:
    """Проверка ролей при старте по метаданным моделей у провайдера (раздел 3.4, GET /health)."""
    if settings.llm_provider_mode == "fake":
        return dict.fromkeys(roles, "fake")
    status: dict[str, str] = {}
    catalogs: dict[str, list[dict[str, Any]]] = {}
    for name, role in roles.items():
        if not role.configured:
            status[name] = "not_configured"
            continue
        if not role.api_key.get_secret_value():
            status[name] = "fail: нет ключа"
            continue
        try:
            if role.base_url not in catalogs:
                catalogs[role.base_url] = await provider.list_models(role)
        except Exception as error:
            status[name] = f"unverified: каталог моделей недоступен ({type(error).__name__})"
            continue
        info = next((m for m in catalogs[role.base_url] if m.get("id") == role.model), None)
        if info is None:
            status[name] = "fail: модель не найдена у провайдера"
            continue
        problems = capability_problems(role, info)
        status[name] = "ok" if not problems else "fail: " + ", ".join(problems)
    conflict = judge_family_conflict(roles)
    if conflict:
        status["judge"] = f"fail: {conflict}"
    return status


def model_family(model: str) -> str:
    """Семейство модели — префикс до «/» у OpenRouter (openai/…, anthropic/…, qwen/…)."""
    return model.split("/", 1)[0].lower() if "/" in model else model.lower()


def judge_family_conflict(roles: dict[str, RoleConfig]) -> str | None:
    """Судья из того же семейства, что и генератор, завышает оценки «своему» стилю (раздел 5.2)."""
    judge = roles.get("judge")
    if judge is None or not judge.configured:
        return None
    for name in ("orchestrator", "slide-writer"):
        other = roles.get(name)
        if (
            other is not None
            and other.configured
            and model_family(other.model) == model_family(judge.model)
        ):
            return f"судья того же семейства, что и {name} ({model_family(judge.model)})"
    return None


def make_tracer(settings: Settings) -> Tracer:
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public.get_secret_value() and secret.get_secret_value():
        return LangfuseTracer(
            public.get_secret_value(), secret.get_secret_value(), settings.langfuse_host
        )
    return NoopTracer()


def make_provider(settings: Settings) -> Provider:
    if settings.llm_provider_mode == "fake":
        return FakeProvider()
    return HttpProvider(settings.llm_timeout_s, settings.llm_max_retries)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(ErrorBody(code=code, message=message).model_dump(), status_code=status)


def _run_from_headers(request: Request) -> RunInfo:
    try:
        return RunInfo(
            run_id=request.headers.get(HEADER_RUN_ID, ""),
            owner_id=request.headers.get(HEADER_OWNER_ID, ""),
            budget_usd=Decimal(request.headers.get(HEADER_BUDGET_USD, "0") or "0"),
            step=request.headers.get(HEADER_STEP, ""),
        )
    except (ValidationError, ArithmeticError, ValueError) as error:
        raise HTTPException(400, f"нужны заголовки {HEADER_RUN_ID}, {HEADER_OWNER_ID}") from error


def _chat_body(request: ChatRequest) -> dict[str, Any]:
    body: dict[str, Any] = {
        "messages": [m.model_dump(exclude_none=True) for m in request.messages],
    }
    if request.response_schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": request.response_schema_name,
                "schema": request.response_schema,
                "strict": False,
            },
        }
    for key in ("tools", "tool_choice", "temperature", "max_tokens"):
        value = getattr(request, key)
        if value is not None:
            body[key] = value
    return body


def _openai_response(result: ProviderResult) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": result.content}
    if result.tool_calls:
        message["tool_calls"] = result.tool_calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": result.model,
        "choices": [{"index": 0, "message": message, "finish_reason": result.finish_reason}],
        "usage": {
            "prompt_tokens": result.tokens_in,
            "completion_tokens": result.tokens_out,
            "total_tokens": result.tokens_in + result.tokens_out,
            "cost_usd": str(result.cost_usd or 0),
        },
    }


def create_app(
    settings: Settings | None = None,
    *,
    run_startup: bool = True,
    service: LlmService | None = None,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resources = Resources()
        provider: Provider | None = None
        if run_startup:
            engine = await run_in_threadpool(startup, settings)
            roles = build_roles(settings)
            provider = make_provider(settings)
            token = settings.mcp_service_token.get_secret_value()
            tools: ToolCaller = McpToolCaller(settings.mcp_url, token, settings.mcp_timeout_s)
            encoders, vector_status = await run_in_threadpool(load_encoders, settings, roles)
            app.state.service = LlmService(
                settings,
                roles,
                provider,
                UsageStore(engine),
                make_tracer(settings),
                tools,
                encoders=encoders,
            )
            resources = Resources(engine=engine, checks={"postgres": lambda: ping(engine)})
            resources.role_status = await check_roles(settings, roles, provider)
            resources.vector_status = vector_status
        elif app.state.service is not None:
            current = app.state.service
            resources.role_status = await check_roles(settings, current.roles, current.provider)
        app.state.resources = resources
        try:
            yield
        finally:
            if isinstance(provider, HttpProvider):
                await provider.aclose()
            current_service: LlmService | None = app.state.service
            if current_service is not None and isinstance(
                current_service.encoders.dense, ProviderDense
            ):
                await current_service.encoders.dense.aclose()
            if app.state.service is not None:
                await asyncio.to_thread(app.state.service.tracer.flush)
            if resources.engine is not None:
                resources.engine.dispose()

    app = FastAPI(title="pptxgen llm", version=__version__, lifespan=lifespan)
    app.state.resources = Resources()
    app.state.service = service
    app.add_middleware(
        ServiceTokenMiddleware,
        token=settings.llm_service_token.get_secret_value(),
        protected_prefixes=("/v1",),
    )

    @app.exception_handler(ServiceError)
    async def service_error(_: Request, error: ServiceError) -> JSONResponse:
        return _error(error.http_status, error.code, str(error))

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, error: ProviderError) -> JSONResponse:
        return _error(error.http_status, error.code, str(error))

    @app.exception_handler(ToolError)
    async def tool_error(_: Request, error: ToolError) -> JSONResponse:
        return _error(502, error.code, str(error))

    def svc(request: Request) -> LlmService:
        current: LlmService | None = request.app.state.service
        if current is None:
            raise HTTPException(503, "сервис ещё не готов")
        return current

    @app.post("/v1/chat", tags=["models"])
    async def chat(body: ChatRequest, request: Request) -> ChatResponse:
        result = await svc(request).chat(body.role, _chat_body(body), body.run)
        return ChatResponse(
            content=result.content,
            tool_calls=[
                ToolCall(
                    id=str(call.get("id", "")),
                    name=str(call.get("function", {}).get("name", "")),
                    arguments=str(call.get("function", {}).get("arguments", "{}")),
                )
                for call in result.tool_calls
            ],
            finish_reason=result.finish_reason,
            model=result.model,
            usage=Usage(
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                cost_usd=result.cost_usd or Decimal(0),
            ),
        )

    @app.post("/v1/chat/completions", tags=["models"])
    async def chat_completions(request: Request) -> JSONResponse:
        """OpenAI-совместимый вход: model = роль, контекст запуска — в заголовках X-*."""
        run = _run_from_headers(request)
        try:
            body = json.loads(await request.body())
        except ValueError as error:
            raise HTTPException(400, "тело запроса — не JSON") from error
        if not isinstance(body, dict) or body.get("stream"):
            raise HTTPException(400, "нужен JSON-объект; stream не поддерживается")
        role = str(body.pop("model", ""))
        allowed = {
            "messages",
            "response_format",
            "tools",
            "tool_choice",
            "temperature",
            "max_tokens",
        }
        payload = {k: v for k, v in body.items() if k in allowed}
        result = await svc(request).chat(role, payload, run)
        return JSONResponse(_openai_response(result))

    @app.post("/v1/tokens", tags=["models"])
    def tokens(body: TokensRequest, request: Request) -> TokensResponse:
        return svc(request).tokens(body.role, body.texts)

    @app.post("/v1/eval/scores", tags=["eval"])
    async def scores(body: ScoresRequest, request: Request) -> CountResponse:
        """Оценки eval-прогона → Langfuse (llm — единственный вход в Langfuse)."""
        tracer = svc(request).tracer
        for item in body.scores:
            tracer.score(Score(body.run.run_id, item.name, item.value, item.comment))
        tracer.flush()
        return CountResponse(count=len(body.scores))

    @app.post("/v1/eval/datasets", tags=["eval"])
    async def datasets(body: DatasetRequest, request: Request) -> CountResponse:
        tracer = svc(request).tracer
        await run_in_threadpool(
            tracer.dataset, body.name, [item.model_dump() for item in body.items]
        )
        tracer.flush()
        return CountResponse(count=len(body.items))

    @app.get("/v1/usage", tags=["usage"])
    async def usage(run_id: str, request: Request) -> UsageSummary:
        owner = request.headers.get(HEADER_OWNER_ID, "")
        if not owner:
            raise HTTPException(400, f"нужен заголовок {HEADER_OWNER_ID}")
        return await svc(request).summary(run_id, owner)

    @app.post("/v1/runs/{run_id}/finish", tags=["usage"])
    async def finish(run_id: str, request: Request) -> UsageSummary:
        owner = request.headers.get(HEADER_OWNER_ID, "")
        if not owner:
            raise HTTPException(400, f"нужен заголовок {HEADER_OWNER_ID}")
        return await svc(request).finish(run_id, owner)

    @app.post("/v1/tools/{name}", tags=["tools"])
    async def tool(name: str, body: ToolRequest, request: Request) -> ToolResponse:
        result = await svc(request).tool(name, body.arguments, body.run)
        return ToolResponse(name=name, result=result)

    @app.post("/v1/embed", tags=["vectors"])
    async def embed(body: EmbedRequest, request: Request) -> EmbedResponse:
        vectors, used, model = await svc(request).embed(body.texts, body.mode, body.run)
        return EmbedResponse(vectors=vectors, model=model, usage=used)

    @app.post("/v1/index", tags=["vectors"])
    async def index(body: IndexRequest, request: Request) -> IndexResponse:
        indexed, deleted, used = await svc(request).index(
            body.chunks, body.run, body.replace_documents
        )
        return IndexResponse(indexed=indexed, deleted=deleted, usage=used)

    @app.post("/v1/search", tags=["vectors"])
    async def search(body: SearchRequest, request: Request) -> SearchResponse:
        hits, used = await svc(request).search(body, body.run)
        return SearchResponse(results=hits, strategy=body.strategy, usage=used)

    @app.get("/health", response_model=HealthResponse, tags=["service"])
    def health(response: Response) -> HealthResponse:
        resources: Resources = app.state.resources
        checks: dict[str, str] = {}
        for name, check in resources.checks.items():
            try:
                check()
                checks[name] = "ok"
            except Exception as error:
                checks[name] = f"fail: {type(error).__name__}"
        db_ok = all(value == "ok" for value in checks.values())
        roles_ok = all(
            not value.startswith(("fail", "unverified")) for value in resources.role_status.values()
        )
        roles_ok = roles_ok and all(
            not value.startswith("fail") for value in resources.vector_status.values()
        )
        checks.update({f"role:{name}": value for name, value in resources.role_status.items()})
        checks.update({f"vectors:{k}": value for k, value in resources.vector_status.items()})
        if not db_ok:
            response.status_code = 503
        status = "fail" if not db_ok else ("ok" if roles_ok else "degraded")
        return HealthResponse(status=status, service="llm", version=__version__, checks=checks)

    return app


app = create_app()
