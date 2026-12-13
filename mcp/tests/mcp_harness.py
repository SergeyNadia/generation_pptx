"""Вызов инструментов mcp в тестах по настоящему HTTP (ASGI) с JWT вызывающего.

Инструменты mcp без токена не работают, поэтому тесты ходят так же, как llm: Streamable HTTP,
Authorization: Bearer <JWT llm>. Решение backend о доступе подменяет `Authz` — он записывает
вопросы и отвечает по правилу.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_service.access import AccessControl
from mcp_service.server import ServiceState, create_app
from mcp_service.settings import Settings
from pptxgen_contracts.gateway_api import AuthzDecision, AuthzRequest
from pptxgen_contracts.testing import auth, trusted

Rule = Callable[[AuthzRequest], AuthzDecision]


def allow_all(request: AuthzRequest) -> AuthzDecision:
    return AuthzDecision(allow=True, ttl_s=30)


@dataclass
class Authz:
    """Подмена backend /internal/authz/check."""

    rule: Rule = allow_all
    asked: list[AuthzRequest] = field(default_factory=list)

    async def decide(self, request: AuthzRequest) -> AuthzDecision:
        self.asked.append(request)
        return self.rule(request)


def settings() -> Settings:
    return Settings(trusted_service_keys=trusted("llm"), mcp_allowed_hosts="mcp")


def ensure_access(state: ServiceState, authz: Authz | None = None) -> Authz:
    if state.access is None or authz is not None:
        authz = authz or Authz()
        state.access = AccessControl(authz, state.cache)
    backend = state.access.backend
    return backend if isinstance(backend, Authz) else Authz()


def _owner_job(arguments: dict[str, Any]) -> tuple[str, str]:
    key = str(arguments.get("key") or arguments.get("source_key") or "")
    parts = key.split("/")
    if len(parts) > 2 and parts[1] not in ("", "..", "."):
        return parts[1], parts[2] if parts[0] == "uploads" else "j"
    return "u", "j"


async def call(
    state: ServiceState,
    name: str,
    arguments: dict[str, Any],
    *,
    owner: str | None = None,
    job: str | None = None,
    run: str = "run-1",
    scope: tuple[str, ...] = ("tools",),
    issuer: str = "llm",
    headers: dict[str, str] | None = None,
) -> Any:
    """Вызов инструмента от имени владельца (по умолчанию — владелец из ключа файла)."""
    ensure_access(state)
    guess_owner, guess_job = _owner_job(arguments)
    owner, job = owner or guess_owner, job or guess_job
    app = create_app(settings(), run_startup=False, state=state)
    token = headers or auth(issuer, "mcp", owner, scope, run_id=run, job_id=job, step="test")
    async with app.router.lifespan_context(app):
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://mcp", headers=token
        )
        async with http, Client(streamable_http_client("http://mcp/mcp", http_client=http)) as c:
            return await c.call_tool(name, arguments)


def text(result: Any) -> str:
    return " ".join(getattr(block, "text", "") for block in result.content)
