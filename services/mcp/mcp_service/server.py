"""MCP-сервер pptxgen — шлюз LLM-операций и инструментов (замечания преподавателя, п. 2, 3, 7, 8).

Кто вызывает: backend и worker (JWT Ed25519, aud=mcp, право tools; CLI оценки — ещё eval).
Как проверяется доступ (access.py): владелец и запуск — из JWT; ключи файлов — свои; право на
каждую операцию mcp спрашивает у backend и кэширует ответ.

Инструменты (Streamable HTTP, путь /mcp):
- модели: chat, count_tokens, embed, run_usage, finish_run — через llm (llm-lb);
- ретривер Qdrant: index_chunks, retrieve;
- файлы: scan_file (ClamAV), parse_document (Docling + OCR), render_preview (LibreOffice),
  find_image (банк картинок);
- Langfuse: get_prompt, push_scores, push_dataset, get_dataset, prompt_metrics,
  propose_prompt_fix, promote_prompt.
OpenAI-совместимый вход POST /v1/chat/completions — для Deep Agent, RAGAS и DeepEval.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pptxgen_contracts import (
    HealthResponse,
    ProtectedPath,
    ServiceJwtMiddleware,
    ServiceTokenSigner,
    ServiceTokenVerifier,
    claims_from_scope,
    parse_trusted_keys,
)
from pptxgen_contracts.cache import AsyncCache, MemoryCache, RedisCache, make_cache
from pptxgen_contracts.gateway_api import (
    ACTION_CHAT,
    ACTION_EMBED,
    ACTION_EVAL,
    ACTION_INDEX,
    ACTION_PROMPT_READ,
    ACTION_RETRIEVE,
    ACTION_TOKENS,
    ACTION_USAGE,
    SCOPE_EVAL,
    SCOPE_TOOLS,
    TOOL_ACTIONS,
    EmbedResult,
)
from pptxgen_contracts.llm_api import CHAT_ROLES, ROLES, IndexChunk, ScoreItem
from pptxgen_contracts.parsed import elements_key
from pptxgen_contracts.storage_keys import InvalidKeyError, validate_key
from qdrant_client import AsyncQdrantClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_service import __version__
from mcp_service.access import (
    AccessControl,
    AccessDeniedError,
    Caller,
    HttpAuthzBackend,
    caller_from_context,
    check_keys,
)
from mcp_service.antivirus import ClamdScanner, Scanner, ScannerError, SignatureScanner
from mcp_service.autofix import PromptFixer, PromptFixError
from mcp_service.images import ImageBank, ImageBankConfig, ImageBankError
from mcp_service.langfuse_hub import Hub, LangfuseHub, MemoryHub, ToolEvent
from mcp_service.llm_client import LlmClient, LlmError, error_from
from mcp_service.parsing import ParseConfig, ParseError, parse
from mcp_service.procs import ProcessFailedError, ProcessTimeoutError
from mcp_service.qdrant_store import CollectionSpec, ensure_collection_with_retry, make_client
from mcp_service.qdrant_tools import VectorError
from mcp_service.render import RenderError, render_pptx
from mcp_service.retriever import Retriever
from mcp_service.settings import Settings, get_settings
from mcp_service.storage import S3Storage, Storage, StorageError

log = logging.getLogger("pptxgen.mcp")
MCP_PATH = "/mcp"
GATEWAY_PATH = "/v1"
CALLERS = frozenset({"backend", "worker"})
EXPECTED_ERRORS = (
    StorageError,
    InvalidKeyError,
    ScannerError,
    RenderError,
    ProcessFailedError,
    ProcessTimeoutError,
    ImageBankError,
    VectorError,
    ParseError,
    PromptFixError,
    KeyError,
    ValueError,
)


@dataclass
class ServiceState:
    """Ресурсы, которые создаются при старте и нужны инструментам и /health."""

    access: AccessControl | None = None
    llm: LlmClient | None = None
    retriever: Retriever | None = None
    hub: Hub = field(default_factory=MemoryHub)
    fixer: PromptFixer | None = None
    cache: AsyncCache = field(default_factory=lambda: MemoryCache("mcp:"))
    qdrant: AsyncQdrantClient | None = None
    collection: str = "chunks"
    spec: CollectionSpec | None = None
    storage: Storage | None = None
    scanner: Scanner = field(default_factory=SignatureScanner)
    images: ImageBank | None = None
    parse_config: ParseConfig | None = None
    tool_timeout_s: float = 120.0

    def require_storage(self) -> Storage:
        if self.storage is None:
            raise StorageError("хранилище S3 не настроено")
        return self.storage

    def require_access(self) -> AccessControl:
        if self.access is None:
            raise AccessDeniedError("проверка прав не настроена: доступ закрыт")
        return self.access

    def require_llm(self) -> LlmClient:
        if self.llm is None:
            raise LlmError("llm_unavailable", "llm не настроен", 503)
        return self.llm

    def require_retriever(self) -> Retriever:
        if self.retriever is None:
            raise VectorError("ретривер не настроен (Qdrant или llm)")
        return self.retriever

    def require_fixer(self) -> PromptFixer:
        if self.fixer is None:
            raise PromptFixError("автоисправление не настроено (нужен llm)")
        return self.fixer


def _summary(arguments: dict[str, Any]) -> dict[str, Any]:
    """Что писать в трейс о вызове: без текстов документов и сообщений модели."""
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str):
            out[key] = value if len(value) <= 200 else f"<{len(value)} символов>"
        elif isinstance(value, list):
            out[key] = f"<{len(value)} шт.>"
        elif isinstance(value, int | float | bool) or value is None:
            out[key] = value
    return out


async def _guarded[T](
    state: ServiceState,
    ctx: Context | None,
    name: str,
    arguments: dict[str, Any],
    work: Callable[[Caller], Awaitable[T]],
    scope: str = SCOPE_TOOLS,
    kind: str = "tool",
) -> T:
    """Единая обёртка инструмента: вызывающий, ошибки с кодом, событие в трейсе запуска.

    Ошибки уходят вызывающему как is_error с текстом «<код>: <причина>»: forbidden,
    budget_exceeded, коды llm, tool_error.
    """
    caller: Caller | None = None
    error_text: str | None = None
    result: Any = None
    try:
        caller = caller_from_context(ctx, scope)
        done: T = await work(caller)
        result = done
        return done
    except AccessDeniedError as error:
        error_text = f"forbidden: {error}"
        raise ToolError(error_text) from error
    except LlmError as error:
        error_text = f"{error.code}: {error.message}"
        raise ToolError(error_text) from error
    except EXPECTED_ERRORS as error:
        error_text = f"tool_error: {type(error).__name__}: {error}"
        raise ToolError(error_text) from error
    finally:
        if caller is not None and caller.run_id:
            output = result if isinstance(result, dict) and len(json.dumps(result)) < 4000 else None
            state.hub.record(
                ToolEvent(
                    caller.run_id,
                    caller.owner_id,
                    caller.step,
                    f"{kind}:{name}",
                    kind,
                    _summary(arguments),
                    output,
                    error_text,
                )
            )


def build_server(state: ServiceState | None = None) -> MCPServer:
    state = state or ServiceState()
    server = MCPServer(name="pptxgen-mcp", version=__version__)

    async def allow(caller: Caller, action: str, keys: list[str] | None = None) -> Decimal:
        decision = await state.require_access().check(caller, action, keys or [])
        return decision.budget_usd

    @server.tool(description="Проверка связи: возвращает 'pong'.")
    def ping() -> str:
        return "pong"

    # ------------------------------------------------------------ модели (через llm)

    @server.tool(
        name="chat",
        description="Вызов роли модели (orchestrator, slide-writer, judge) с проверкой прав.",
    )
    async def chat(
        role: str,
        messages: list[dict[str, Any]],
        ctx: Context,
        response_schema: dict[str, Any] | None = None,
        response_schema_name: str = "response",
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        prompt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        arguments = {
            "role": role,
            "messages": messages,
            "response_schema_name": response_schema_name,
        }

        async def work(caller: Caller) -> dict[str, Any]:
            if role not in CHAT_ROLES:
                raise ValueError(f"неизвестная роль {role!r}")
            budget = await allow(caller, ACTION_CHAT.format(role=role))
            body: dict[str, Any] = {
                "role": role,
                "messages": messages,
                "response_schema_name": response_schema_name,
            }
            optional = {
                "response_schema": response_schema,
                "tools": tools,
                "tool_choice": tool_choice,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "prompt": prompt,
            }
            body.update({k: v for k, v in optional.items() if v is not None})
            answer = await state.require_llm().chat(caller.run(budget), body)
            return answer.model_dump(mode="json")

        return await _guarded(state, ctx, "chat", arguments, work, kind="llm")

    @server.tool(name="count_tokens", description="Токены текстов токенайзером роли.")
    async def count_tokens(role: str, texts: list[str], ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            if role not in ROLES:
                raise ValueError(f"неизвестная роль {role!r}")
            budget = await allow(caller, ACTION_TOKENS)
            answer = await state.require_llm().tokens(caller.run(budget), role, texts)
            return answer.model_dump(mode="json")

        return await _guarded(state, ctx, "count_tokens", {"role": role, "texts": texts}, work)

    @server.tool(name="embed", description="dense-эмбеддинги текстов (семантическое чанкование).")
    async def embed(texts: list[str], ctx: Context, mode: str = "document") -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            if mode not in ("document", "query"):
                raise ValueError("mode: document или query")
            budget = await allow(caller, ACTION_EMBED)
            answer = await state.require_llm().encode(caller.run(budget), texts, mode, ["dense"])
            result = EmbedResult(vectors=answer.dense or [], model=answer.model, usage=answer.usage)
            return result.model_dump(mode="json")

        return await _guarded(state, ctx, "embed", {"texts": texts, "mode": mode}, work)

    @server.tool(name="run_usage", description="Расход запуска (run_id из токена).")
    async def run_usage(ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            budget = await allow(caller, ACTION_USAGE)
            answer = await state.require_llm().usage(caller.run(budget))
            return answer.model_dump(mode="json")

        return await _guarded(state, ctx, "run_usage", {}, work)

    @server.tool(name="finish_run", description="Закрыть трейс запуска и вернуть итог расхода.")
    async def finish_run(ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            budget = await allow(caller, ACTION_USAGE)
            answer = await state.require_llm().finish(caller.run(budget))
            await asyncio.to_thread(state.hub.flush)
            return answer.model_dump(mode="json")

        return await _guarded(state, ctx, "finish_run", {}, work)

    # ------------------------------------------------------------ ретривер Qdrant (п. 8)

    @server.tool(
        name="index_chunks",
        description="Индексация чанков: векторы в llm, точки в Qdrant (owner_id — из токена).",
    )
    async def index_chunks_tool(
        chunks: list[dict[str, Any]], ctx: Context, replace_documents: bool = False
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            items = [IndexChunk.model_validate(c) for c in chunks]
            if not items or len(items) > 2000:
                raise ValueError("нужно от 1 до 2000 чанков")
            if caller.job_id and any(c.job_id != caller.job_id for c in items):
                raise AccessDeniedError("чанки другой задачи")
            budget = await allow(caller, ACTION_INDEX)
            result = await state.require_retriever().index(
                caller.run(budget), items, replace_documents
            )
            return result.model_dump(mode="json")

        arguments = {"chunks": chunks, "replace_documents": replace_documents}
        return await _guarded(state, ctx, "index_chunks", arguments, work, kind="retriever")

    @server.tool(
        name="retrieve",
        description=(
            "Поиск чанков задачи: dense+sparse → RRF → ColBERT (hybrid_colbert), hybrid, "
            "dense, sparse. Фильтр owner_id и job_id ставит ретривер."
        ),
    )
    async def retrieve(
        query: str,
        job_id: str,
        ctx: Context,
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            if not query.strip() or len(query) > 4000:
                raise ValueError("запрос: 1–4000 символов")
            if caller.job_id and job_id != caller.job_id:
                raise AccessDeniedError("поиск только по своей задаче")
            budget = await allow(caller, ACTION_RETRIEVE)
            result = await state.require_retriever().retrieve(
                caller.run(budget),
                query,
                job_id,
                top_k=max(1, min(top_k, 100)),
                prefetch_k=max(1, min(prefetch_k, 500)),
                strategy=strategy,
            )
            return result.model_dump(mode="json")

        arguments = {"query": query, "job_id": job_id, "top_k": top_k, "strategy": strategy}
        return await _guarded(state, ctx, "retrieve", arguments, work, kind="retriever")

    # ------------------------------------------------------------ файлы

    @server.tool(name="scan_file", description="Антивирус для файла по ключу S3 (uploads/…).")
    async def scan_file(key: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            check_keys(caller, "scan_file", [key])
            await allow(caller, TOOL_ACTIONS["scan_file"], [key])
            data = await asyncio.to_thread(state.require_storage().get, key, ("uploads",))
            return dict(await asyncio.to_thread(state.scanner.scan, data))

        return await _guarded(state, ctx, "scan_file", {"key": key}, work)

    @server.tool(
        name="parse_document",
        description=(
            "Разбор документа Docling (+OCR) по ключу uploads/…; DoclingDocument JSON → "
            "parsed/<owner>/<document_id>.json, элементы для чанкования → …elements.json."
        ),
    )
    async def parse_document(key: str, document_id: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            check_keys(caller, "parse_document", [key])
            await allow(caller, TOOL_ACTIONS["parse_document"], [key])
            owner = caller.owner_id
            if state.parse_config is None:
                raise ParseError("Docling не настроен")
            storage = state.require_storage()
            data = await asyncio.to_thread(storage.get, key, ("uploads",))
            answer, document, elements = await asyncio.to_thread(
                parse, key, document_id, data, state.parse_config
            )
            if document is not None and elements is not None:
                doc_id = str(uuid.UUID(document_id))
                target = f"parsed/{owner}/{doc_id}.json"
                body = json.dumps(document, ensure_ascii=False).encode()
                await asyncio.to_thread(storage.put, target, body, "application/json", ("parsed",))
                answer["parsed_key"] = target
                target = elements_key(owner, doc_id)
                body = elements.model_dump_json().encode()
                await asyncio.to_thread(storage.put, target, body, "application/json", ("parsed",))
                answer["elements_key"] = target
            return dict(answer)

        arguments = {"key": key, "document_id": document_id}
        return await _guarded(state, ctx, "parse_document", arguments, work)

    @server.tool(
        name="render_preview",
        description="PNG-превью слайдов .pptx (versions/…) в previews/<owner>/<version>/NNN.png.",
    )
    async def render_preview(key: str, ctx: Context, width_px: int = 1280) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            check_keys(caller, "render_preview", [key])
            await allow(caller, TOOL_ACTIONS["render_preview"], [key])
            parts = key.split("/")
            owner, version = parts[1], PurePosixPath(parts[-1]).stem
            storage = state.require_storage()
            pptx = await asyncio.to_thread(storage.get, key, ("versions",))
            width = max(320, min(width_px, 2560))
            pngs = await asyncio.to_thread(render_pptx, pptx, state.tool_timeout_s, width)
            keys = []
            for number, png in enumerate(pngs, start=1):
                target = f"previews/{owner}/{version}/{number:03d}.png"
                await asyncio.to_thread(storage.put, target, png, "image/png", ("previews",))
                keys.append(target)
            return {"keys": keys, "slides": len(keys)}

        return await _guarded(state, ctx, "render_preview", {"key": key}, work)

    @server.tool(
        name="find_image",
        description="Картинка из банка по запросу; сохраняется в images/<owner>/…",
    )
    async def find_image(query: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, TOOL_ACTIONS["find_image"])
            if state.images is None:
                raise ImageBankError("банк картинок не настроен")
            found = await state.images.find(query)
            digest = hashlib.sha256(found.data).hexdigest()[:32]
            key = validate_key(f"images/{caller.owner_id}/{digest}{found.extension}", ("images",))
            storage = state.require_storage()
            await asyncio.to_thread(storage.put, key, found.data, found.media_type, ("images",))
            return {
                "key": key,
                "media_type": found.media_type,
                "width": found.width,
                "height": found.height,
                "author": found.author,
                "source_url": found.source_url,
            }

        return await _guarded(state, ctx, "find_image", {"query": query}, work)

    # ------------------------------------------------------------ Langfuse (п. 7)

    @server.tool(
        name="get_prompt",
        description="Промпт из Langfuse по метке (production, candidate); found=false — нет.",
    )
    async def get_prompt(name: str, ctx: Context, label: str = "production") -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            if label != "production" and not caller.is_eval:
                raise AccessDeniedError("метки кроме production — только для оценки")
            await allow(caller, ACTION_PROMPT_READ)
            return (await state.hub.get_prompt(name, label)).model_dump(mode="json")

        return await _guarded(state, ctx, "get_prompt", {"name": name, "label": label}, work)

    @server.tool(
        name="publish_prompt",
        description="Встроенный промпт → Langfuse (метка production), если его там ещё нет.",
    )
    async def publish_prompt(
        name: str,
        text: str,
        ctx: Context,
        invariants: list[str] | None = None,
        only_if_missing: bool = True,
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            missing = [p for p in invariants or [] if p not in text]
            if missing:
                raise PromptFixError(f"в тексте нет защитных фраз: {missing}")
            current = await state.hub.get_prompt(name, "production")
            if current.found and only_if_missing:
                return {"name": name, "version": current.version, "created": False}
            config = {"invariants": invariants or [], "source": "bundled"}
            version = await state.hub.create_prompt(
                name, text, ["production"], config, "встроенный текст из backend"
            )
            return {"name": name, "version": version, "created": True}

        arguments = {"name": name, "text": text}
        return await _guarded(state, ctx, "publish_prompt", arguments, work, SCOPE_EVAL)

    @server.tool(name="llm_health", description="Статус ролей и деплойментов llm (для оценки).")
    async def llm_health(ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            return await state.require_llm().health()

        return await _guarded(state, ctx, "llm_health", {}, work, SCOPE_EVAL)

    @server.tool(name="push_scores", description="Оценки запуска в Langfuse (CLI оценки).")
    async def push_scores(
        scores: list[dict[str, Any]], ctx: Context, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            items = [ScoreItem.model_validate(s).model_dump() for s in scores]
            await allow(caller, ACTION_EVAL)
            run_id = caller.run_id or "eval"
            count = await state.hub.push_scores(run_id, items, metadata or {})
            return {"count": count}

        return await _guarded(state, ctx, "push_scores", {"scores": scores}, work, SCOPE_EVAL)

    @server.tool(name="push_dataset", description="Датасет кейсов в Langfuse (id элемента — ключ).")
    async def push_dataset(name: str, items: list[dict[str, Any]], ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            return {"count": await state.hub.push_dataset(name, items)}

        arguments = {"name": name, "items": items}
        return await _guarded(state, ctx, "push_dataset", arguments, work, SCOPE_EVAL)

    @server.tool(name="get_dataset", description="Элементы датасета из Langfuse.")
    async def get_dataset(name: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            return {"items": await state.hub.get_dataset(name)}

        return await _guarded(state, ctx, "get_dataset", {"name": name}, work, SCOPE_EVAL)

    @server.tool(name="prompt_metrics", description="Средние метрики версий промпта (Langfuse).")
    async def prompt_metrics(name: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            return {"name": name, "versions": await state.hub.prompt_metrics(name)}

        return await _guarded(state, ctx, "prompt_metrics", {"name": name}, work, SCOPE_EVAL)

    @server.tool(
        name="propose_prompt_fix",
        description="Исправить промпт по провалам eval: новая версия с меткой candidate.",
    )
    async def propose_prompt_fix(
        name: str,
        failures: list[dict[str, Any]],
        ctx: Context,
        current_text: str = "",
        invariants: list[str] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            budget = await allow(caller, ACTION_CHAT.format(role="orchestrator"))
            proposal = await state.require_fixer().propose(
                caller.run(budget), name, current_text, failures, invariants or [], notes
            )
            return proposal.model_dump(mode="json")

        arguments = {"name": name, "failures": failures}
        return await _guarded(state, ctx, "propose_prompt_fix", arguments, work, SCOPE_EVAL)

    @server.tool(
        name="promote_prompt",
        description="Сравнить метрики кандидата с production и при улучшении перевести метку.",
    )
    async def promote_prompt(
        name: str,
        baseline: dict[str, float],
        candidate: dict[str, float],
        attacks_passed: bool,
        ctx: Context,
        version: int | None = None,
        baseline_version: int | None = None,
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, ACTION_EVAL)
            decision = await state.require_fixer().promote(
                name, version, baseline, candidate, attacks_passed, baseline_version
            )
            return decision.model_dump(mode="json")

        arguments = {"name": name, "version": version, "attacks_passed": attacks_passed}
        return await _guarded(state, ctx, "promote_prompt", arguments, work, SCOPE_EVAL)

    # ------------------------------------------------------------ служебное

    @server.custom_route("/health", methods=["GET"], include_in_schema=False)  # type: ignore[untyped-decorator]
    async def health(_: Request) -> JSONResponse:
        checks: dict[str, str] = {}
        if state.qdrant is not None:
            try:
                await state.qdrant.get_collection(state.collection)
                checks["qdrant"] = "ok"
            except Exception as error:
                checks["qdrant"] = f"fail: {type(error).__name__}"
        if isinstance(state.scanner, ClamdScanner):
            alive = await asyncio.to_thread(state.scanner.ping)
            checks["clamd"] = "ok" if alive else "fail: нет ответа"
        if isinstance(state.cache, RedisCache):
            checks["redis"] = "ok" if await state.cache.ping() else "fail: нет ответа"
        ok = all(value == "ok" for value in checks.values())
        body = HealthResponse(
            status="ok" if ok else "fail", service="mcp", version=__version__, checks=checks
        )
        return JSONResponse(body.model_dump(), status_code=200 if ok else 503)

    @server.custom_route(f"{GATEWAY_PATH}/chat/completions", methods=["POST"])  # type: ignore[untyped-decorator]
    async def chat_completions(request: Request) -> JSONResponse:
        """OpenAI-совместимый шлюз: model = роль. Права — как у инструмента chat."""
        claims = claims_from_scope(request.scope)
        if claims is None:
            return _gateway_error(401, "unauthorized", "нужен токен сервиса")
        caller = Caller.from_claims(claims)
        try:
            body = json.loads(await request.body())
        except ValueError:
            return _gateway_error(400, "bad_request", "тело запроса — не JSON")
        role = str(body.get("model", "")) if isinstance(body, dict) else ""
        if role not in CHAT_ROLES:
            return _gateway_error(400, "unknown_role", f"неизвестная роль {role!r}")
        if role == "judge" and not caller.is_eval:
            return _gateway_error(403, "forbidden", "роль judge — только для оценки")
        try:
            decision = await state.require_access().check(caller, ACTION_CHAT.format(role=role))
            run = caller.run(decision.budget_usd)
            response = await state.require_llm().raw("POST", "/v1/chat/completions", run, body)
        except AccessDeniedError as error:
            return _gateway_error(403, "forbidden", str(error))
        except LlmError as error:
            return _gateway_error(error.status, error.code, error.message)
        if response.status_code >= 400:
            failure = error_from(response)
            return _gateway_error(response.status_code, failure.code, failure.message)
        state.hub.record(
            ToolEvent(caller.run_id, caller.owner_id, caller.step, f"llm:{role}", "tool", {}, None)
        )
        return JSONResponse(response.json())

    return server


def _gateway_error(status: int, code: str, message: str) -> JSONResponse:
    # формат OpenAI: клиент (ChatOpenAI) кладёт error в body исключения
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def make_scanner(settings: Settings) -> Scanner:
    if settings.antivirus_mode == "signature":
        return SignatureScanner()
    return ClamdScanner(settings.clamd_address, timeout_s=settings.tool_timeout_s)


def make_image_bank(settings: Settings) -> ImageBank | None:
    key = settings.image_bank_api_key.get_secret_value()
    if not key:
        return None
    hosts = {h.strip().lower() for h in settings.image_bank_allowed_hosts.split(",") if h.strip()}
    return ImageBank(ImageBankConfig(settings.image_bank, key, hosts, settings.image_bank_api_url))


def make_hub(settings: Settings, cache: AsyncCache) -> Hub:
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public.get_secret_value() and secret.get_secret_value():
        return LangfuseHub(
            public.get_secret_value(),
            secret.get_secret_value(),
            settings.langfuse_host,
            cache,
            settings.prompt_cache_ttl_s,
        )
    return MemoryHub()


def make_verifier(settings: Settings) -> ServiceTokenVerifier:
    return ServiceTokenVerifier("mcp", parse_trusted_keys(settings.trusted_service_keys))


def protected_paths() -> tuple[ProtectedPath, ...]:
    return (
        ProtectedPath(MCP_PATH, CALLERS, SCOPE_TOOLS),
        ProtectedPath(GATEWAY_PATH, CALLERS, SCOPE_TOOLS),
    )


def startup_state(settings: Settings, state: ServiceState) -> ServiceState:
    """Ресурсы из настроек (без сети: коллекция Qdrant создаётся в lifespan)."""
    state.tool_timeout_s = settings.tool_timeout_s
    redis_url = settings.redis_url.get_secret_value()
    state.cache = make_cache(redis_url, "mcp:") if redis_url else MemoryCache("mcp:")
    signer = ServiceTokenSigner("mcp", settings.service_jwt_private_key.get_secret_value())
    state.access = AccessControl(
        HttpAuthzBackend(settings.backend_url, signer, settings.authz_timeout_s),
        state.cache,
        settings.authz_deny_ttl_s,
    )
    state.llm = LlmClient(settings.llm_url, signer, settings.llm_timeout_s)
    state.hub = make_hub(settings, state.cache)
    state.fixer = PromptFixer(
        state.hub, state.llm, settings.autofix_min_gain, settings.autofix_max_drop
    )
    state.storage = S3Storage(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.s3_bucket,
    )
    state.scanner = make_scanner(settings)
    state.parse_config = ParseConfig(
        settings.docling_python,
        settings.docling_artifacts,
        settings.tool_timeout_s,
        settings.max_pages,
    )
    state.images = make_image_bank(settings)
    state.qdrant = make_client(
        settings.qdrant_url,
        settings.qdrant_api_key.get_secret_value(),
        settings.qdrant_grpc_port,
        settings.qdrant_prefer_grpc,
    )
    state.spec = CollectionSpec(
        name=settings.qdrant_collection,
        dense_dim=settings.dense_dim,
        colbert_dim=settings.colbert_dim,
    )
    state.retriever = Retriever(
        state.llm,
        state.qdrant,
        state.spec,
        state.cache,
        batch=settings.index_batch,
        cache_ttl_s=settings.retrieve_cache_ttl_s,
    )
    return state


def create_app(
    settings: Settings | None = None,
    *,
    run_startup: bool = True,
    state: ServiceState | None = None,
) -> Starlette:
    settings = settings or get_settings()
    state = state or ServiceState(collection=settings.qdrant_collection)
    server = build_server(state)
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=[],
        ),
        host="0.0.0.0",  # noqa: S104 — слушаем внутри контейнера; доступ ограничен сетями compose
    )

    mcp_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: Starlette) -> AsyncIterator[None]:
        if run_startup:
            startup_state(settings, state)
            if state.qdrant is not None and state.spec is not None:
                await ensure_collection_with_retry(state.qdrant, state.spec)
        try:
            async with mcp_lifespan(application):
                yield
        finally:
            await asyncio.to_thread(state.hub.flush)
            if run_startup:  # закрываем только то, что открыли сами (тесты передают свой state)
                await close_state(state)

    app.router.lifespan_context = lifespan
    app.add_middleware(
        ServiceJwtMiddleware, verifier=make_verifier(settings), protected=protected_paths()
    )
    return app


async def close_state(state: ServiceState) -> None:
    if state.images is not None:
        await state.images.aclose()
    if state.qdrant is not None:
        await state.qdrant.close()
    if state.llm is not None:
        await state.llm.aclose()
    if state.access is not None and isinstance(state.access.backend, HttpAuthzBackend):
        await state.access.backend.aclose()
    await state.cache.aclose()


app = create_app()
