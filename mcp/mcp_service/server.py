"""MCP-сервер pptxgen — инструменты (карта уровня 1, блок 4; схема 3.4).

Кто вызывает: только llm (JWT Ed25519, aud=mcp, право tools; прогон оценки — ещё eval).
Как проверяется доступ (access.py): владелец и запуск — из JWT; ключи файлов — свои; право на
каждую операцию mcp спрашивает у backend и кэширует ответ.

Инструменты (Streamable HTTP, путь /mcp):
- файлы: scan_file (ClamAV), parse_document (Docling + OCR), find_image (банк картинок);
- презентации: build_pptx, inspect_pptx, edit_pptx, check_pptx (python-pptx),
  render_preview (LibreOffice);
- Retriever: index_chunks, search_chunks (векторы присылает llm, модели mcp не вызывает);
- оценка: check_prompt (переменные и инварианты кандидата промпта), put_eval_file (файл
  кейса датасета в uploads/ прогона оценки).
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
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
    parse_trusted_keys,
)
from pptxgen_contracts.cache import AsyncCache, MemoryCache, RedisCache, make_cache
from pptxgen_contracts.gateway_api import (
    EVAL_FILE_TYPES,
    MAX_EVAL_FILE_BYTES,
    SCOPE_EVAL,
    SCOPE_TOOLS,
    TOOL_ACTIONS,
    IndexPoint,
    QueryVectors,
)
from pptxgen_contracts.parsed import elements_key
from pptxgen_contracts.slides import EditPlan, SlideSpec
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
from mcp_service.decks.checks import DeckCheckError
from mcp_service.decks.editing import EditError, VerificationError
from mcp_service.decks.service import (
    PPTX_MEDIA_TYPE,
    DeckConfig,
    build_deck,
    check_plan,
    edit_deck,
    image_queries,
    inspect_deck,
    report,
)
from mcp_service.images import ImageBank, ImageBankConfig, ImageBankError
from mcp_service.parsing import ParseConfig, ParseError, parse
from mcp_service.procs import ProcessFailedError, ProcessTimeoutError
from mcp_service.prompt_check import prompt_problems
from mcp_service.qdrant_store import CollectionSpec, ensure_collection_with_retry, make_client
from mcp_service.qdrant_tools import VectorError
from mcp_service.render import RenderError, render_pptx
from mcp_service.retriever import Retriever
from mcp_service.settings import Settings, get_settings
from mcp_service.storage import S3Storage, Storage, StorageError

log = logging.getLogger("pptxgen.mcp")
MCP_PATH = "/mcp"
CALLERS = frozenset({"llm"})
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
    KeyError,
    ValueError,
)
MAX_INDEX_POINTS = 2000


@dataclass
class ServiceState:
    """Ресурсы, которые создаются при старте и нужны инструментам и /health."""

    access: AccessControl | None = None
    retriever: Retriever | None = None
    cache: AsyncCache = field(default_factory=lambda: MemoryCache("mcp:"))
    qdrant: AsyncQdrantClient | None = None
    collection: str = "chunks"
    spec: CollectionSpec | None = None
    storage: Storage | None = None
    scanner: Scanner = field(default_factory=SignatureScanner)
    images: ImageBank | None = None
    parse_config: ParseConfig | None = None
    decks: DeckConfig = field(default_factory=DeckConfig)
    tool_timeout_s: float = 120.0

    def require_storage(self) -> Storage:
        if self.storage is None:
            raise StorageError("хранилище S3 не настроено")
        return self.storage

    def require_access(self) -> AccessControl:
        if self.access is None:
            raise AccessDeniedError("проверка прав не настроена: доступ закрыт")
        return self.access

    def require_retriever(self) -> Retriever:
        if self.retriever is None:
            raise VectorError("Retriever не настроен (Qdrant)")
        return self.retriever


async def _guarded[T](
    ctx: Context | None,
    work: Callable[[Caller], Awaitable[T]],
    scope: str = SCOPE_TOOLS,
) -> T:
    """Единая обёртка инструмента: вызывающий из JWT и ошибки с кодом.

    Ошибки уходят вызывающему как is_error с текстом «<код>: <причина>»: forbidden,
    checks_failed, verification_failed, edit_failed, tool_error.
    """
    try:
        caller = caller_from_context(ctx, scope)
        return await work(caller)
    except AccessDeniedError as error:
        raise ToolError(f"forbidden: {error}") from error
    except DeckCheckError as error:
        raise ToolError(f"checks_failed: {'; '.join(error.problems)[:1500]}") from error
    except VerificationError as error:
        raise ToolError(f"verification_failed: {error}") from error
    except EditError as error:
        raise ToolError(f"edit_failed: {error}") from error
    except EXPECTED_ERRORS as error:
        raise ToolError(f"tool_error: {type(error).__name__}: {error}") from error


def _version_of(key: str) -> tuple[str, str]:
    """versions/<owner>/<presentation>/<version>.pptx → (owner, version)."""
    parts = key.split("/")
    if len(parts) != 4 or not parts[3].endswith(".pptx"):
        raise InvalidKeyError("ключ версии: versions/<owner>/<presentation>/<version>.pptx")
    return parts[1], PurePosixPath(parts[3]).stem


def build_server(state: ServiceState | None = None) -> MCPServer:
    state = state or ServiceState()
    server = MCPServer(name="pptxgen-mcp", version=__version__)

    async def allow(caller: Caller, tool: str, keys: list[str] | None = None) -> None:
        keys = keys or []
        check_keys(caller, tool, keys)
        await state.require_access().check(caller, TOOL_ACTIONS[tool], keys)

    async def read(key: str, sections: tuple[str, ...]) -> bytes:
        return await asyncio.to_thread(state.require_storage().get, key, sections)

    async def write(key: str, data: bytes, media_type: str, sections: tuple[str, ...]) -> None:
        await asyncio.to_thread(state.require_storage().put, key, data, media_type, sections)

    async def fetch_image(
        caller: Caller, query: str, exclude: list[str] | None = None
    ) -> tuple[str, bytes, dict[str, Any]]:
        if state.images is None:
            raise ImageBankError("банк картинок не настроен")
        skip = frozenset(PurePosixPath(k).stem for k in exclude or [])
        found = await state.images.find(query, skip)
        digest = hashlib.sha256(found.data).hexdigest()[:32]
        key = validate_key(f"images/{caller.owner_id}/{digest}{found.extension}", ("images",))
        await write(key, found.data, found.media_type, ("images",))
        info = {
            "media_type": found.media_type,
            "width": found.width,
            "height": found.height,
            "author": found.author,
            "source_url": found.source_url,
        }
        return key, found.data, info

    @server.tool(description="Проверка связи: возвращает 'pong'.")
    def ping() -> str:
        return "pong"

    # ------------------------------------------------------------ файлы

    @server.tool(name="scan_file", description="Антивирус для файла по ключу S3 (uploads/…).")
    async def scan_file(key: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, "scan_file", [key])
            return dict(await asyncio.to_thread(state.scanner.scan, await read(key, ("uploads",))))

        return await _guarded(ctx, work)

    @server.tool(
        name="parse_document",
        description=(
            "Разбор документа Docling (+OCR) по ключу uploads/…; DoclingDocument и элементы "
            "пишутся в parsed/<owner>/…, элементы возвращаются в ответе для чанкования в llm."
        ),
    )
    async def parse_document(key: str, document_id: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, "parse_document", [key])
            if state.parse_config is None:
                raise ParseError("Docling не настроен")
            data = await read(key, ("uploads",))
            answer, document, elements = await asyncio.to_thread(
                parse, key, document_id, data, state.parse_config
            )
            if document is not None and elements is not None:
                owner, doc_id = caller.owner_id, str(uuid.UUID(document_id))
                target = f"parsed/{owner}/{doc_id}.json"
                body = json.dumps(document, ensure_ascii=False).encode()
                await write(target, body, "application/json", ("parsed",))
                answer["parsed_key"] = target
                target = elements_key(owner, doc_id)
                await write(
                    target, elements.model_dump_json().encode(), "application/json", ("parsed",)
                )
                answer["elements_key"] = target
                answer["elements"] = elements.model_dump(mode="json")
            return dict(answer)

        return await _guarded(ctx, work)

    @server.tool(
        name="find_image",
        description=(
            "Картинка из банка по запросу (на английском); проверка формата и размера, "
            "images/<owner>/…; exclude — ключи картинок, которые уже есть на других слайдах"
        ),
    )
    async def find_image(
        query: str, ctx: Context, exclude: list[str] | None = None
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, "find_image")
            key, _, info = await fetch_image(caller, query, (exclude or [])[:50])
            return {"key": key, **info}

        return await _guarded(ctx, work)

    # ------------------------------------------------------------ презентации

    @server.tool(
        name="build_pptx",
        description=(
            "Сборка .pptx из SlideSpec (python-pptx): шаблон, текст, таблицы, диаграммы, "
            "картинки из images/, анимации, фильтр ссылок; проверки до записи в versions/."
        ),
    )
    async def build_pptx(
        key: str,
        title: str,
        slides: list[dict[str, Any]],
        ctx: Context,
        expected_slides: int | None = None,
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            _version_of(key)
            image_keys = [str(s["image_key"]) for s in slides if s.get("image_key")]
            await allow(caller, "build_pptx", [key, *image_keys])
            items: list[tuple[SlideSpec, bytes | None]] = []
            for item in slides:
                spec = SlideSpec.model_validate(item["spec"])
                image_key = item.get("image_key")
                image = await read(str(image_key), ("images",)) if image_key else None
                items.append((spec, image))
            deck = await asyncio.to_thread(
                build_deck, title[:255], items, expected_slides, state.decks
            )
            await write(key, deck.data, PPTX_MEDIA_TYPE, ("versions",))
            return {"key": key, "slide_count": deck.slide_count, "warnings": deck.warnings}

        return await _guarded(ctx, work)

    @server.tool(
        name="inspect_pptx",
        description=(
            "Структура .pptx и хэши XML слайдов (SHA-256). copy_to — копия исходника без внешних "
            "ссылок в versions/ (версия 1 при правке загрузки); оригинал не меняется."
        ),
    )
    async def inspect_pptx(
        source_key: str, ctx: Context, copy_to: str | None = None
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            keys = [source_key, *([copy_to] if copy_to else [])]
            if copy_to:
                _version_of(copy_to)
            await allow(caller, "inspect_pptx", keys)
            data = await read(source_key, ("uploads", "versions"))
            deck = await asyncio.to_thread(inspect_deck, data, state.decks)
            key = source_key
            if copy_to:
                await write(copy_to, deck.data, PPTX_MEDIA_TYPE, ("versions",))
                key = copy_to
            return {
                "key": key,
                "slide_count": deck.slide_count,
                "slide_hashes": deck.slide_hashes,
                "structure": deck.structure,
                "removed_links": deck.removed_links,
            }

        return await _guarded(ctx, work)

    @server.tool(
        name="edit_pptx",
        description=(
            "Операции Editor-агента к копии .pptx: replace_text, add_slide, delete_slide, "
            "move_slide, set_notes, duplicate_slide, replace_image, update_table, update_chart; "
            "сверка хэшей нетронутых слайдов. dry_run — только проверка операций."
        ),
    )
    async def edit_pptx(
        source_key: str,
        plan: dict[str, Any],
        ctx: Context,
        target_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            parsed = EditPlan.model_validate(plan)
            if not dry_run and not target_key:
                raise ValueError("нужен target_key")
            if target_key:
                _version_of(target_key)
            await allow(caller, "edit_pptx", [source_key, *([target_key] if target_key else [])])
            data = await read(source_key, ("versions",))
            if dry_run:
                try:
                    await asyncio.to_thread(check_plan, data, parsed)
                except EditError as error:
                    return {"ok": False, "error": str(error)}
                return {"ok": True, "error": ""}
            images: dict[str, bytes] = {}
            for query in image_queries(parsed):
                try:
                    _, images[query], _ = await fetch_image(caller, query)
                except ImageBankError as error:
                    log.warning("edit_pptx: картинка не найдена (%s)", error)
            result = await asyncio.to_thread(edit_deck, data, parsed, images, state.decks)
            assert target_key is not None  # noqa: S101 — проверено выше
            await write(target_key, result.data, PPTX_MEDIA_TYPE, ("versions",))
            return {
                "key": target_key,
                "slide_count": result.slide_count,
                "slide_hashes": result.slide_hashes,
                "operations": [op.model_dump(mode="json") for op in parsed.operations],
                "warnings": result.warnings,
            }

        return await _guarded(ctx, work)

    @server.tool(
        name="render_preview",
        description="PNG-превью слайдов .pptx (versions/…) в previews/<owner>/<version>/NNN.png.",
    )
    async def render_preview(key: str, ctx: Context, width_px: int = 1280) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            owner, version = _version_of(key)
            await allow(caller, "render_preview", [key])
            pptx = await read(key, ("versions",))
            width = max(320, min(width_px, 2560))
            pngs = await asyncio.to_thread(render_pptx, pptx, state.tool_timeout_s, width)
            keys = []
            for number, png in enumerate(pngs, start=1):
                target = f"previews/{owner}/{version}/{number:03d}.png"
                await write(target, png, "image/png", ("previews",))
                keys.append(target)
            return {"keys": keys, "slides": len(keys)}

        return await _guarded(ctx, work)

    @server.tool(
        name="check_pptx",
        description=(
            "Проверки готовой версии: текст влезает, PNG-превью построены, не пустые и их "
            "столько же, сколько слайдов."
        ),
    )
    async def check_pptx(
        key: str, ctx: Context, previews: list[str] | None = None
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            owner, version = _version_of(key)
            previews_ = list(previews or [])
            expected = [
                f"previews/{owner}/{version}/{n:03d}.png" for n in range(1, len(previews_) + 1)
            ]
            if previews_ != expected:
                raise AccessDeniedError("ключи превью не совпадают с версией")
            await allow(caller, "check_pptx", [key, *previews_])
            data = await read(key, ("versions",))
            pngs = [await read(p, ("previews",)) for p in previews_]
            return {"warnings": await asyncio.to_thread(report, data, pngs)}

        return await _guarded(ctx, work)

    # ------------------------------------------------------------ Retriever

    @server.tool(
        name="index_chunks",
        description=(
            "Retriever: точки Qdrant из чанков с текстом и тремя векторами (dense, sparse, "
            "ColBERT); owner_id — из токена; replace_documents удаляет устаревшие точки "
            "документов (кроме keep_ids)."
        ),
    )
    async def index_chunks_tool(
        points: list[dict[str, Any]],
        ctx: Context,
        replace_documents: bool = False,
        keep_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            items = [IndexPoint.model_validate(p) for p in points]
            if not items or len(items) > MAX_INDEX_POINTS:
                raise ValueError(f"нужно от 1 до {MAX_INDEX_POINTS} чанков")
            if caller.job_id and any(p.job_id != caller.job_id for p in items):
                raise AccessDeniedError("чанки другой задачи")
            await allow(caller, "index_chunks")
            if keep_ids is not None and len(keep_ids) > 50_000:
                raise ValueError("слишком много keep_ids")
            result = await state.require_retriever().index(
                caller.owner_id, items, replace_documents, keep_ids
            )
            return result.model_dump(mode="json")

        return await _guarded(ctx, work)

    @server.tool(
        name="search_chunks",
        description=(
            "Retriever: поиск чанков задачи по векторам запроса — dense+sparse → RRF → ColBERT "
            "(hybrid_colbert), hybrid, dense, sparse. Фильтр owner_id и job_id ставит Retriever."
        ),
    )
    async def search_chunks_tool(
        job_id: str,
        vectors: dict[str, Any],
        ctx: Context,
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            if caller.job_id and job_id != caller.job_id:
                raise AccessDeniedError("поиск только по своей задаче")
            query = QueryVectors.model_validate(vectors)
            await allow(caller, "search_chunks")
            result = await state.require_retriever().search(
                caller.owner_id,
                job_id,
                query,
                top_k=max(1, min(top_k, 100)),
                prefetch_k=max(1, min(prefetch_k, 500)),
                strategy=strategy,
            )
            return result.model_dump(mode="json")

        return await _guarded(ctx, work)

    # ------------------------------------------------------------ автоисправление

    @server.tool(
        name="check_prompt",
        description=(
            "Проверка кандидата промпта: те же переменные {{…}}, все защитные фразы на месте, "
            "разумная длина. Для агента-исправителя в llm."
        ),
    )
    async def check_prompt(
        original: str, candidate: str, ctx: Context, invariants: list[str] | None = None
    ) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            await allow(caller, "check_prompt")
            problems = prompt_problems(original, candidate, list(invariants or []))
            return {"ok": not problems, "problems": problems}

        return await _guarded(ctx, work, SCOPE_EVAL)

    @server.tool(
        name="put_eval_file",
        description=(
            "Файл кейса датасета оценки → uploads/<owner>/<job>/… (только с правом eval); "
            "дальше кейс идёт тем же путём, что задача: scan_file, parse_document, inspect_pptx."
        ),
    )
    async def put_eval_file(name: str, data_b64: str, ctx: Context) -> dict[str, Any]:
        async def work(caller: Caller) -> dict[str, Any]:
            ext = PurePosixPath(name).suffix.lower()
            if ext not in EVAL_FILE_TYPES:
                raise ValueError(f"тип файла {ext!r} не поддерживается")
            if not caller.job_id:
                raise AccessDeniedError("в токене нет job_id прогона")
            try:
                data = base64.b64decode(data_b64, validate=True)
            except (binascii.Error, ValueError) as error:
                raise ValueError("data_b64: не base64") from error
            if not data or len(data) > MAX_EVAL_FILE_BYTES:
                raise ValueError("файл пустой или больше 20 МБ")
            key = validate_key(
                f"uploads/{caller.owner_id}/{caller.job_id}/{uuid.uuid4().hex}{ext}", ("uploads",)
            )
            await allow(caller, "put_eval_file")
            await write(key, data, EVAL_FILE_TYPES[ext], ("uploads",))
            return {"key": key}

        return await _guarded(ctx, work, SCOPE_EVAL)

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

    return server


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


def make_verifier(settings: Settings) -> ServiceTokenVerifier:
    return ServiceTokenVerifier("mcp", parse_trusted_keys(settings.trusted_service_keys))


def protected_paths() -> tuple[ProtectedPath, ...]:
    return (ProtectedPath(MCP_PATH, CALLERS, SCOPE_TOOLS),)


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
        state.qdrant, state.spec, state.cache, cache_ttl_s=settings.retrieve_cache_ttl_s
    )
    state.decks = DeckConfig(
        max_slides=settings.max_slides,
        allowed_hosts=settings.link_hosts,
        template=Path(settings.pptx_template) if settings.pptx_template else None,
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
    if state.access is not None and isinstance(state.access.backend, HttpAuthzBackend):
        await state.access.backend.aclose()
    await state.cache.aclose()


app = create_app()
