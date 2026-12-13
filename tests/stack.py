"""Стек в одном процессе для сквозных тестов — та же цепочка, что в compose (карта уровня 1):

    backend ──JWT backend──▶ llm ──JWT llm──▶ models
                              └───JWT llm──▶ mcp ──JWT mcp──▶ backend (/internal/authz/check)

- backend: настоящее приложение FastAPI (порты в памяти или Postgres/S3), LlmClient —
  HttpLlmClient (POST /v1/jobs, поток NDJSON) к llm в процессе;
- llm: настоящее приложение (Core Engine: граф, Deep Agent, правка, Quality Gate) со шлюзом
  Gateway: бюджет и учёт в памяти (MemoryUsageStore), трейсы — MemoryTracer;
- models: настоящее приложение (fake-провайдер или мок), принимает только JWT llm;
- mcp: настоящее приложение в uvicorn на 127.0.0.1 (MCP по HTTP, как контейнер), доступ
  спрашивает у backend по HTTP с JWT mcp.

Файлы mcp пишет и читает в том же хранилище, что backend (как общий бакет SeaweedFS).
"""

import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import uvicorn
from app.adapters.llm_client import HttpLlmClient
from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import FileStore, Repository, RunContext
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from llm_engine.clients.mcp import McpClient
from llm_engine.clients.models import ModelsClient
from llm_engine.core.agent import models_chat_model
from llm_engine.core.prompt_store import PromptStore
from llm_engine.engine import build_runner
from llm_engine.gateway import Gateway
from llm_engine.langfuse_hub import MemoryHub
from llm_engine.main import Engine
from llm_engine.main import create_app as create_llm
from llm_engine.ports import RunContext as EngineContext
from llm_engine.settings import Settings as LlmSettings
from llm_engine.tracing import MemoryTracer
from llm_engine.usage import MemoryUsageStore
from mcp_service.access import AccessControl, HttpAuthzBackend
from mcp_service.server import ServiceState
from mcp_service.server import create_app as create_mcp
from mcp_service.settings import Settings as McpSettings
from models_service.main import create_app as create_models
from models_service.provider import FakeProvider, Provider
from models_service.roles import build_pools, build_roles
from models_service.service import ModelsService
from models_service.settings import Settings as ModelsSettings
from pptxgen_contracts.storage_keys import validate_key
from pptxgen_contracts.testing import private_key, signer, trusted
from pydantic import SecretStr


class BackendFilesForMcp:
    """mcp читает и пишет те же объекты, что backend (как общий бакет SeaweedFS)."""

    def __init__(self, files: FileStore) -> None:
        self.files = files

    def get(self, key: str, allowed_prefixes: tuple[str, ...]) -> bytes:
        return self.files.get(validate_key(key, allowed_prefixes))

    def put(self, key: str, data: bytes, content_type: str, allowed: tuple[str, ...]) -> None:
        self.files.put(validate_key(key, allowed), data, content_type)


class AppTransport(httpx.BaseTransport):
    """Синхронный httpx-транспорт к ASGI-приложению в процессе (вместо сети между контейнерами)."""

    def __init__(self, app: Any) -> None:
        self.client = TestClient(app)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        answer = self.client.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.read(),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
        )
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Uvicorn:
    """Приложение в uvicorn в отдельном потоке (как контейнер mcp)."""

    def __init__(self, app: Any, port: int | None = None) -> None:
        self.port = port or free_port()
        config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self.server.started:
            raise RuntimeError("uvicorn не запустился")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@dataclass
class Stack:
    container: Container
    backend: TestClient
    llm_app: Any
    gateway: Gateway
    models: ModelsService
    usage: Any  # MemoryUsageStore или UsageStore (база llm в Postgres)
    tracer: MemoryTracer
    mcp_state: ServiceState
    mcp: Uvicorn
    hub: MemoryHub
    settings: BackendSettings
    extra: dict[str, Any] = field(default_factory=dict)

    def user(self, login: str = "alice") -> str:
        """owner_id пользователя (создаётся при первом вызове)."""
        repo = self.container.repo
        found = repo.get_user_by_login(login)
        if found is None:
            found = repo.create_user(login, "hash", f"owner-{login}")
        return found.owner_id

    def run_context(
        self, login: str = "alice", scenario: str = "generate", step: str = "plan"
    ) -> EngineContext:
        """Задача в работе: backend разрешает инструменты только ей и её run_id."""
        owner = self.user(login)
        repo = self.container.repo
        job = repo.create_job(owner, "запрос")
        run_id = uuid.uuid4()
        repo.update_job(owner, job.id, status="running", scenario=scenario, run_id=run_id)
        return EngineContext(owner, run_id, job.id, Decimal("0.20"), step=step)

    def login(self, login: str = "alice", password: str = "password123") -> dict[str, str]:  # noqa: S107
        self.backend.post("/auth/register", json={"login": login, "password": password})
        token = self.backend.post("/auth/login", json={"login": login, "password": password})
        return {"Authorization": f"Bearer {token.json()['access_token']}"}

    def close(self) -> None:
        self.mcp.stop()


def build_stack(
    *,
    files: FileStore | None = None,
    repo: Repository | None = None,
    models_settings: dict[str, Any] | None = None,
    provider: Provider | None = None,
    encoders: Any = None,
    mcp_state: ServiceState | None = None,
    autostart: bool = False,
    agent_model: Any = None,
    backend_settings: dict[str, Any] | None = None,
    llm_settings: dict[str, Any] | None = None,
    checkpointer: Any = None,
    usage: Any = None,
) -> Stack:
    files = files or MemoryFileStore()
    repo = repo or MemoryRepository()

    # ── models
    settings_models = ModelsSettings(
        **{
            "trusted_service_keys": trusted("llm"),
            "llm_provider_mode": "fake",
            **(models_settings or {}),
        }
    )
    models = ModelsService(
        settings_models,
        build_roles(settings_models),
        provider or FakeProvider(),
        encoders=encoders,
        pools=build_pools(settings_models),
    )
    models_app = create_models(settings_models, run_startup=False, service=models)

    # ── mcp (порт известен заранее: llm и backend должны знать адрес)
    mcp_port = free_port()
    state = mcp_state or ServiceState()
    state.storage = state.storage or BackendFilesForMcp(files)

    # ── llm
    llm_signer = signer("llm")
    settings_llm = LlmSettings(
        **{
            "env": "test",
            "trusted_service_keys": trusted("backend", "worker"),
            "service_jwt_private_key": SecretStr(private_key("llm")),
            "models_url": "http://models",
            "mcp_url": f"http://127.0.0.1:{mcp_port}",
            **(llm_settings or {}),
        }
    )
    usage = usage if usage is not None else MemoryUsageStore()
    tracer, hub = MemoryTracer(), MemoryHub()
    models_client = ModelsClient("http://models", llm_signer, transport=AppTransport(models_app))
    mcp_client = McpClient(settings_llm.mcp_url, llm_signer, 60)
    gateway = Gateway(models_client, mcp_client, usage, tracer, settings_llm.max_budget_usd)
    factory = agent_model or models_chat_model(
        gateway,
        llm_signer,
        "http://models",
        http_client=httpx.Client(transport=AppTransport(models_app)),
    )
    runner = build_runner(
        settings_llm, gateway, PromptStore(hub, ttl_s=0), checkpointer or InMemorySaver(), factory
    )
    engine = Engine(runner=runner, gateway=gateway, slots=threading.BoundedSemaphore(4))
    llm_app = create_llm(settings_llm, run_startup=False, engine=engine)

    # ── backend
    settings = BackendSettings(
        **{
            "env": "test",
            "jwt_secret": SecretStr("s" * 40),
            "llm_url": "http://llm",
            "service_jwt_private_key": SecretStr(private_key("backend")),
            "trusted_service_keys": trusted("mcp"),
            **(backend_settings or {}),
        }
    )
    llm = HttpLlmClient("http://llm", signer("backend"), 120, transport=AppTransport(llm_app))
    container = Container(settings, repo, files, llm, autostart=autostart)
    backend_app = create_backend(settings, run_startup=False, container=container)

    # ── mcp: доступ решает backend
    state.access = AccessControl(
        HttpAuthzBackend(
            "http://backend", signer("mcp"), transport=httpx.ASGITransport(app=backend_app)
        ),
        state.cache,
    )
    mcp_settings = McpSettings(trusted_service_keys=trusted("llm"), mcp_allowed_hosts="127.0.0.1:*")
    server = Uvicorn(create_mcp(mcp_settings, run_startup=False, state=state), mcp_port)
    return Stack(
        container=container,
        backend=TestClient(backend_app),
        llm_app=llm_app,
        gateway=gateway,
        models=models,
        usage=usage,
        tracer=tracer,
        mcp_state=state,
        mcp=server,
        hub=hub,
        settings=settings,
    )


def run_ctx(owner: str, job: uuid.UUID) -> RunContext:
    """Контекст backend для прямых вызовов HttpLlmClient в тестах."""
    return RunContext(owner, uuid.uuid4(), job, Decimal("0.20"), step="test")
