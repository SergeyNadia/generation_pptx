"""Проверка доступа к операциям с LLM и инструментам — в одном месте, в mcp (замечание п. 2).

Порядок для каждого вызова инструмента или шлюза:
1. JWT вызывающего (backend или worker) уже проверен middleware: подпись Ed25519, aud=mcp,
   срок, право `tools`. Отсюда владелец (sub), run_id, job_id и шаг (ctx).
2. Локальные проверки без сети: ключи файлов только своего владельца и нужного раздела
   хранилища (uploads/, versions/), job_id в ключе совпадает с задачей запуска.
3. Запрос прав у backend (замечание п. 3): POST /internal/authz/check с JWT mcp → backend
   отвечает allow/deny, бюджет запуска и срок жизни ответа. Ответ кэшируется (п. 5):
   разрешение — на ttl_s из ответа, отказ — коротко (AUTHZ_DENY_TTL_S).
4. Бюджет из ответа backend уходит в llm внутри JWT mcp → llm.

Backend недоступен — отказ (fail closed), а не «пропустить».
"""

import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx
from mcp.server.mcpserver import Context
from pptxgen_contracts import ServiceClaims, ServiceTokenSigner
from pptxgen_contracts.cache import AsyncCache, MemoryCache
from pptxgen_contracts.gateway_api import (
    KEY_SECTIONS,
    SCOPE_AUTHZ,
    SCOPE_EVAL,
    SCOPE_TOOLS,
    AuthzDecision,
    AuthzRequest,
)
from pptxgen_contracts.llm_api import RunInfo
from pptxgen_contracts.service_auth import SERVICE_CLAIMS_KEY
from pptxgen_contracts.storage_keys import InvalidKeyError, validate_key

log = logging.getLogger("pptxgen.mcp.access")


class AccessDeniedError(Exception):
    """Нет прав на операцию: инструмент вернёт is_error, шлюз — 403."""

    code = "forbidden"


@dataclass(frozen=True)
class Caller:
    """Кто вызывает mcp и в рамках какого запуска (из проверенного JWT)."""

    issuer: str
    owner_id: str
    scope: frozenset[str]
    run_id: str
    job_id: str
    step: str

    @classmethod
    def from_claims(cls, claims: ServiceClaims) -> "Caller":
        ctx = claims.context
        return cls(
            issuer=claims.issuer,
            owner_id=claims.subject,
            scope=claims.scope,
            run_id=str(ctx.get("run_id") or ""),
            job_id=str(ctx.get("job_id") or ""),
            step=str(ctx.get("step") or "")[:120],
        )

    @property
    def is_eval(self) -> bool:
        return SCOPE_EVAL in self.scope

    def run(self, budget_usd: Decimal) -> RunInfo:
        if not self.run_id:
            raise AccessDeniedError("в токене нет run_id: операция с моделью вне запуска")
        return RunInfo(
            run_id=self.run_id, owner_id=self.owner_id, budget_usd=budget_usd, step=self.step
        )


def caller_from_context(ctx: Context | None, required_scope: str = SCOPE_TOOLS) -> Caller:
    """Вызывающий из HTTP-запроса MCP. Вызов не по HTTP (нет токена) — отказ."""
    request = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
        except ValueError:
            request = None
    state = getattr(request, "state", None)
    claims = getattr(state, SERVICE_CLAIMS_KEY, None) if state is not None else None
    if not isinstance(claims, ServiceClaims):
        raise AccessDeniedError("вызов без токена сервиса")
    if required_scope not in claims.scope:
        raise AccessDeniedError(f"нет права {required_scope!r}")
    return Caller.from_claims(claims)


def check_keys(caller: Caller, tool: str, keys: Iterable[str]) -> list[str]:
    """Локальная проверка ключей файлов: свой владелец, свой раздел, своя задача."""
    sections = KEY_SECTIONS.get(tool, ())
    checked = []
    for key in keys:
        try:
            validate_key(key, sections)
        except InvalidKeyError as error:
            raise AccessDeniedError(f"ключ отклонён: {error}") from error
        parts = key.split("/")
        if parts[1] != caller.owner_id:
            raise AccessDeniedError("ключ файла принадлежит другому владельцу")
        if parts[0] == "uploads" and caller.job_id and parts[2] != caller.job_id:
            raise AccessDeniedError("файл другой задачи")
        checked.append(key)
    return checked


class AuthzBackend(Protocol):
    async def decide(self, request: AuthzRequest) -> AuthzDecision: ...


class HttpAuthzBackend:
    """Запрос прав у backend: POST /internal/authz/check, JWT mcp (aud=backend, scope authz)."""

    def __init__(
        self,
        base_url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.signer = signer
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport
        )

    async def decide(self, request: AuthzRequest) -> AuthzDecision:
        headers = self.signer.header("backend", "mcp", scope=[SCOPE_AUTHZ])
        try:
            response = await self.client.post(
                "/internal/authz/check", json=request.model_dump(mode="json"), headers=headers
            )
        except httpx.HTTPError as error:
            log.warning("backend недоступен для проверки прав: %s", type(error).__name__)
            return AuthzDecision(allow=False, reason="backend недоступен", ttl_s=0)
        if response.status_code != 200:
            log.warning("backend ответил на проверку прав %s", response.status_code)
            return AuthzDecision(allow=False, reason=f"backend: {response.status_code}", ttl_s=0)
        return AuthzDecision.model_validate(response.json())

    async def aclose(self) -> None:
        await self.client.aclose()


class AccessControl:
    """Решения backend с кэшем (п. 5): одинаковые вопросы в пределах ttl backend не задаём."""

    def __init__(
        self, backend: AuthzBackend, cache: AsyncCache | None = None, deny_ttl_s: int = 5
    ) -> None:
        self.backend = backend
        self.cache: AsyncCache = cache or MemoryCache("mcp:")
        self.deny_ttl_s = deny_ttl_s
        self.asked = 0  # сколько раз реально спросили backend (для тестов и метрик)

    async def check(self, caller: Caller, action: str, keys: Iterable[str] = ()) -> AuthzDecision:
        request = AuthzRequest(
            owner_id=caller.owner_id,
            action=action,
            run_id=caller.run_id or None,
            job_id=caller.job_id or None,
            keys=sorted(set(keys)),
            eval=caller.is_eval,
        )
        cache_key = (
            "authz:"
            + hashlib.sha256(
                json.dumps(request.model_dump(mode="json"), sort_keys=True).encode()
            ).hexdigest()
        )
        cached = await self.cache.get(cache_key)
        if cached is not None:
            decision = AuthzDecision.model_validate_json(cached)
        else:
            self.asked += 1
            decision = await self.backend.decide(request)
            ttl = decision.ttl_s if decision.allow else min(decision.ttl_s, self.deny_ttl_s)
            if ttl > 0:
                await self.cache.set(cache_key, decision.model_dump_json().encode(), ttl)
        if not decision.allow:
            raise AccessDeniedError(decision.reason or f"нет прав на {action}")
        return decision


def deny_message(error: AccessDeniedError) -> dict[str, Any]:
    return {"code": AccessDeniedError.code, "message": str(error)}
