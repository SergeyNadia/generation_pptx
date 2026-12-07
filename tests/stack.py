"""Стек в одном процессе для сквозных тестов: backend → mcp → llm, как в compose.

- backend: настоящее приложение FastAPI (порты в памяти или Postgres/S3), ModelClient —
  McpModelClient: MCP по HTTP с JWT backend (Ed25519);
- mcp: настоящее приложение в uvicorn на свободном порту 127.0.0.1 (отдельный поток);
  права спрашивает у backend (/internal/authz/check по HTTP с JWT mcp), модели — у llm;
- llm: настоящее приложение FastAPI (fake-провайдер или мок), вход только с JWT mcp.

Файлы mcp читает из того же хранилища, что пишет backend (как общий бакет SeaweedFS).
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
from app.adapters.mcp_client import McpModelClient
from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import FileStore, Repository, RunContext
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.main import create_app as create_llm
from llm_service.provider import FakeProvider, Provider
from llm_service.roles import build_pools, build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.access import AccessControl, HttpAuthzBackend
from mcp_service.autofix import PromptFixer
from mcp_service.langfuse_hub import MemoryHub
from mcp_service.llm_client import LlmClient
from mcp_service.server import ServiceState
from mcp_service.server import create_app as create_mcp
from mcp_service.settings import Settings as McpSettings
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
    models: McpModelClient
    llm: LlmService
    usage: MemoryUsageStore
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
    ) -> RunContext:
        """Задача в работе: права у backend выдаются только на неё и её run_id."""
        owner = self.user(login)
        repo = self.container.repo
        job = repo.create_job(owner, "запрос")
        run_id = uuid.uuid4()
        repo.update_job(owner, job.id, status="running", scenario=scenario, run_id=run_id)
        return RunContext(owner, run_id, job.id, Decimal("0.20"), step=step)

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
    llm_settings: dict[str, Any] | None = None,
    provider: Provider | None = None,
    encoders: Any = None,
    mcp_state: ServiceState | None = None,
    checkpointer: Any = None,
    autostart: bool = False,
    agent_model: Any = None,
    backend_settings: dict[str, Any] | None = None,
) -> Stack:
    files = files or MemoryFileStore()
    repo = repo or MemoryRepository()

    settings_llm = LlmSettings(
        **{
            "trusted_service_keys": trusted("mcp"),
            "llm_provider_mode": "fake",
            **(llm_settings or {}),
        }
    )
    usage, tracer = MemoryUsageStore(), MemoryTracer()
    llm = LlmService(
        settings_llm,
        build_roles(settings_llm),
        provider or FakeProvider(),
        usage,
        tracer,
        encoders=encoders,
        pools=build_pools(settings_llm),
    )
    llm_app = create_llm(settings_llm, run_startup=False, service=llm)

    mcp_signer = signer("mcp")
    state = mcp_state or ServiceState()
    state.storage = state.storage or BackendFilesForMcp(files)
    state.llm = LlmClient("http://llm", mcp_signer, transport=httpx.ASGITransport(app=llm_app))
    hub = state.hub if isinstance(state.hub, MemoryHub) else MemoryHub()
    state.hub = hub
    state.fixer = PromptFixer(hub, state.llm, 0.02, 0.05)
    if state.retriever is not None:
        state.retriever.llm = state.llm

    port = free_port()
    settings = BackendSettings(
        **{
            "env": "test",
            "jwt_secret": SecretStr("s" * 40),
            "mcp_url": f"http://127.0.0.1:{port}",
            "service_jwt_private_key": SecretStr(private_key("backend")),
            "trusted_service_keys": trusted("mcp"),
            **(backend_settings or {}),
        }
    )
    models = McpModelClient(settings.mcp_url, signer("backend"), 60)
    container = Container(
        settings,
        repo,
        files,
        models,
        checkpointer=checkpointer,
        autostart=autostart,
        agent_model=agent_model,
    )
    backend_app = create_backend(settings, run_startup=False, container=container)
    state.access = AccessControl(
        HttpAuthzBackend(
            "http://backend", mcp_signer, transport=httpx.ASGITransport(app=backend_app)
        ),
        state.cache,
    )
    mcp_settings = McpSettings(
        trusted_service_keys=trusted("backend", "worker"), mcp_allowed_hosts="127.0.0.1:*"
    )
    mcp_app = create_mcp(mcp_settings, run_startup=False, state=state)
    server = Uvicorn(mcp_app, port)
    return Stack(
        container=container,
        backend=TestClient(backend_app),
        models=models,
        llm=llm,
        usage=usage,
        tracer=tracer,
        mcp_state=state,
        mcp=server,
        hub=hub,
        settings=settings,
    )
