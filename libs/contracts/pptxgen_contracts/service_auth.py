"""Контракт аутентификации между сервисами: backend → llm и llm → mcp.

Сервис-вызыватель передаёт общий секрет в заголовке `Authorization: Bearer <token>`.
Сравнение — за постоянное время. Пустой ожидаемый токен означает «закрыто для всех»
(fail closed), а не «открыто для всех».

`ServiceTokenMiddleware` — чистый ASGI-middleware без зависимостей от фреймворка,
поэтому его используют и FastAPI (llm), и Starlette-приложение MCP-сервера (mcp).
"""

import hmac
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

SERVICE_TOKEN_HEADER = "authorization"  # noqa: S105 — имя заголовка, не секрет

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def bearer_token_matches(header_value: str | None, expected_token: str) -> bool:
    """True, если заголовок Authorization содержит ожидаемый Bearer-токен."""
    if not expected_token or not header_value:
        return False
    scheme, _, token = header_value.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return hmac.compare_digest(token.strip().encode(), expected_token.encode())


class ServiceTokenMiddleware:
    """Требует Bearer-токен для путей с заданными префиксами; остальные пропускает."""

    def __init__(self, app: ASGIApp, *, token: str, protected_prefixes: tuple[str, ...]) -> None:
        self.app = app
        self.token = token
        self.protected_prefixes = protected_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and str(scope.get("path", "")).startswith(
            self.protected_prefixes
        ):
            header = _header(scope, SERVICE_TOKEN_HEADER.encode())
            if not bearer_token_matches(header, self.token):
                await _unauthorized(send)
                return
        await self.app(scope, receive, send)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return bytes(value).decode("latin-1")
    return None


async def _unauthorized(send: Send) -> None:
    body = b'{"detail":"unauthorized"}'
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
