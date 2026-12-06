"""MCP-сервер pptxgen по HTTP (Streamable HTTP, путь /mcp).

Инструменты: scan_file (ClamAV), parse_document (Docling + OCR Tesseract), render_preview
(LibreOffice → PNG), find_image (банк картинок), index_chunks, search_chunks
и delete_chunks (Qdrant).
Все инструменты принимают ключи файлов, а не байты. Клиент — только llm (раздел 2.4, п. 5);
вызовы подписываются MCP_SERVICE_TOKEN. При старте создаётся коллекция chunks в Qdrant.
"""

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pptxgen_contracts import HealthResponse, ServiceTokenMiddleware
from pptxgen_contracts.parsed import elements_key
from pptxgen_contracts.storage_keys import InvalidKeyError, validate_key
from qdrant_client import AsyncQdrantClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_service import __version__
from mcp_service.antivirus import ClamdScanner, Scanner, ScannerError, SignatureScanner
from mcp_service.images import ImageBank, ImageBankConfig, ImageBankError
from mcp_service.parsing import ParseConfig, ParseError, parse
from mcp_service.procs import ProcessFailedError, ProcessTimeoutError
from mcp_service.qdrant_store import CollectionSpec, ensure_collection_with_retry, make_client
from mcp_service.qdrant_tools import VectorError, delete_chunks, index_chunks, search_chunks
from mcp_service.render import RenderError, render_pptx
from mcp_service.settings import Settings, get_settings
from mcp_service.storage import S3Storage, Storage, StorageError

MCP_PATH = "/mcp"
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


@dataclass
class ServiceState:
    """Ресурсы, которые создаются при старте и нужны инструментам и /health."""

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

    def require_qdrant(self) -> tuple[AsyncQdrantClient, CollectionSpec]:
        if self.qdrant is None or self.spec is None:
            raise VectorError("Qdrant не настроен")
        return self.qdrant, self.spec


async def _guarded(coro: Any) -> Any:
    """Ожидаемые ошибки инструментов → ToolError: llm получает is_error с понятной причиной."""
    try:
        return await coro
    except EXPECTED_ERRORS as error:
        raise ToolError(f"{type(error).__name__}: {error}") from error


def build_server(state: ServiceState | None = None) -> MCPServer:
    state = state or ServiceState()
    server = MCPServer(name="pptxgen-mcp", version=__version__)

    @server.tool(description="Проверка связи: возвращает 'pong'.")
    def ping() -> str:
        return "pong"

    @server.tool(name="scan_file", description="Антивирус для файла по ключу S3 (uploads/…).")
    async def scan_file(key: str) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            data = await asyncio.to_thread(state.require_storage().get, key, ("uploads",))
            return await asyncio.to_thread(state.scanner.scan, data)

        return dict(await _guarded(run()))

    @server.tool(
        name="parse_document",
        description=(
            "Разбор документа Docling (+OCR) по ключу uploads/…; DoclingDocument JSON → "
            "parsed/<owner>/<document_id>.json, элементы для чанкования → …elements.json."
        ),
    )
    async def parse_document(key: str, document_id: str) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            validate_key(key, ("uploads",))
            owner = key.split("/")[1]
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
            return answer

        return dict(await _guarded(run()))

    @server.tool(
        name="render_preview",
        description="PNG-превью слайдов .pptx (versions/…) в previews/<owner>/<version>/NNN.png.",
    )
    async def render_preview(key: str, width_px: int = 1280) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            validate_key(key, ("versions",))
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

        return dict(await _guarded(run()))

    @server.tool(
        name="find_image",
        description="Картинка из банка по запросу; сохраняется в images/<owner>/…",
    )
    async def find_image(query: str, owner_id: str) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            if state.images is None:
                raise ImageBankError("банк картинок не настроен")
            found = await state.images.find(query)
            digest = hashlib.sha256(found.data).hexdigest()[:32]
            key = validate_key(f"images/{owner_id}/{digest}{found.extension}", ("images",))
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

        return dict(await _guarded(run()))

    @server.tool(name="index_chunks", description="Запись точек чанков в Qdrant (3 вектора).")
    async def index_chunks_tool(owner_id: str, points: list[dict[str, Any]]) -> dict[str, Any]:
        client, spec = state.require_qdrant()
        return dict(await _guarded(index_chunks(client, spec, owner_id, points)))

    @server.tool(
        name="delete_chunks",
        description="Удаление точек документов задачи, кроме keep_ids (переиндексация).",
    )
    async def delete_chunks_tool(
        owner_id: str, job_id: str, document_ids: list[str], keep_ids: list[str]
    ) -> dict[str, Any]:
        client, spec = state.require_qdrant()
        return dict(
            await _guarded(delete_chunks(client, spec, owner_id, job_id, document_ids, keep_ids))
        )

    @server.tool(
        name="search_chunks",
        description=(
            "Поиск чанков в пределах owner_id и job_id. strategy: hybrid_colbert "
            "(dense+sparse → RRF → ColBERT), hybrid, dense, sparse."
        ),
    )
    async def search_chunks_tool(
        owner_id: str,
        job_id: str,
        dense: list[float] | None = None,
        sparse: dict[str, Any] | None = None,
        colbert: dict[str, Any] | list[list[float]] | None = None,
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> dict[str, Any]:
        client, spec = state.require_qdrant()
        return dict(
            await _guarded(
                search_chunks(
                    client,
                    spec,
                    owner_id,
                    job_id,
                    dense,
                    sparse,
                    colbert,
                    top_k,
                    prefetch_k,
                    strategy,
                )
            )
        )

    # Декоратор custom_route в SDK MCP без аннотаций типов.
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
            state.tool_timeout_s = settings.tool_timeout_s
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
            await ensure_collection_with_retry(state.qdrant, state.spec)
        try:
            async with mcp_lifespan(application):
                yield
        finally:
            if state.images is not None:
                await state.images.aclose()
            if state.qdrant is not None:
                await state.qdrant.close()

    app.router.lifespan_context = lifespan
    app.add_middleware(
        ServiceTokenMiddleware,
        token=settings.mcp_service_token.get_secret_value(),
        protected_prefixes=(MCP_PATH,),
    )
    return app


app = create_app()
