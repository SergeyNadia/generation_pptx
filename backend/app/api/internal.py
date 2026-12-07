"""Внутренний API backend для mcp (замечание п. 3: MCP запрашивает доступы у бекенда).

Вход только с JWT mcp (Ed25519, aud=backend, право authz) — проверяет ServiceJwtMiddleware;
снаружи (api-lb, frontend) путь /internal не проксируется.
"""

from fastapi import APIRouter, HTTPException, Request, status
from pptxgen_contracts import claims_from_scope
from pptxgen_contracts.gateway_api import AuthzDecision, AuthzRequest
from starlette.concurrency import run_in_threadpool

from app.api.deps import ContainerDep

router = APIRouter(prefix="/internal", tags=["internal"])


@router.post("/authz/check")
async def authz_check(
    body: AuthzRequest, request: Request, container: ContainerDep
) -> AuthzDecision:
    """Можно ли выполнить операцию: владелец, задача, сценарий, ключи файлов, бюджет."""
    if claims_from_scope(request.scope) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "нужен токен сервиса")
    return await run_in_threadpool(container.policy.decide, body)
