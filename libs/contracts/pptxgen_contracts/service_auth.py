"""JWT-авторизация между сервисами (замечание преподавателя, п. 4).

Схема вызовов: backend и worker → mcp → llm; mcp → backend (запрос прав, /internal).
У каждого вызывающего сервиса свой закрытый ключ Ed25519; получатель знает только открытые
ключи тех, кому разрешено к нему ходить. Утечка ключа одного сервиса не позволяет выдать
себя за другой, а получатель не может подписать токен от имени вызывающего.

Токен короткий (по умолчанию 60 с, проверка не принимает срок больше MAX_TTL_S) и несёт:
- iss — кто вызывает (backend, worker, mcp), aud — кому (mcp, llm, backend);
- sub — от чьего имени (owner_id пользователя или имя сервиса);
- scope — что разрешено (например, `tools`, `llm`, `authz`);
- ctx — контекст запуска (run_id, job_id, step, budget_usd) для учёта и трейсов.

`ServiceJwtMiddleware` — чистый ASGI-middleware: его используют и FastAPI (llm, backend),
и Starlette-приложение MCP-сервера. Пустой список доверенных ключей = закрыто для всех.
"""

import base64
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ALGORITHM = "EdDSA"
DEFAULT_TTL_S = 60
MAX_TTL_S = 300
LEEWAY_S = 5
SERVICE_CLAIMS_KEY = "service_claims"  # scope["state"][...] после проверки

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class ServiceAuthError(Exception):
    """Токен сервиса отсутствует, подделан, просрочен или выдан не тому получателю."""


class KeyConfigError(ValueError):
    """Ключ в окружении задан неверно."""


# ---------------------------------------------------------------- ключи


def generate_keypair() -> tuple[str, str]:
    """Новая пара Ed25519: (закрытый ключ, открытый ключ) в base64url без «=»."""
    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return _b64(seed), _b64(public)


def load_private_key(value: str) -> Ed25519PrivateKey:
    raw = _unb64(value, "закрытый ключ")
    if len(raw) != 32:
        raise KeyConfigError("закрытый ключ Ed25519 — 32 байта в base64url")
    return Ed25519PrivateKey.from_private_bytes(raw)


def load_public_key(value: str) -> Ed25519PublicKey:
    raw = _unb64(value, "открытый ключ")
    if len(raw) != 32:
        raise KeyConfigError("открытый ключ Ed25519 — 32 байта в base64url")
    return Ed25519PublicKey.from_public_bytes(raw)


def public_key_of(private_value: str) -> str:
    public = load_private_key(private_value).public_key()
    return _b64(public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def parse_trusted_keys(spec: str | Mapping[str, str]) -> dict[str, Ed25519PublicKey]:
    """`backend:<pub>,worker:<pub>` или словарь → {имя сервиса: открытый ключ}.

    Пустые элементы пропускаются (ключ ещё не сгенерирован → этого сервиса не пускаем).
    """
    pairs: Iterable[tuple[str, str]]
    if isinstance(spec, Mapping):
        pairs = spec.items()
    else:
        items = [item.strip() for item in spec.split(",") if item.strip()]
        parsed = []
        for item in items:
            name, sep, value = item.partition(":")
            if not sep or not name.strip():
                raise KeyConfigError(f"ожидается <сервис>:<ключ>, получено {item[:20]!r}…")
            parsed.append((name.strip(), value.strip()))
        pairs = parsed
    trusted: dict[str, Ed25519PublicKey] = {}
    for name, value in pairs:
        if value:
            trusted[name] = load_public_key(value)
    return trusted


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(value: str, what: str) -> bytes:
    text = value.strip()
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as error:
        raise KeyConfigError(f"{what}: не base64url") from error


# ---------------------------------------------------------------- подпись и проверка


@dataclass(frozen=True)
class ServiceClaims:
    issuer: str
    audience: str
    subject: str
    scope: frozenset[str]
    context: dict[str, Any] = field(default_factory=dict)
    token_id: str = ""
    expires_at: int = 0

    def require_scope(self, name: str) -> None:
        if name not in self.scope:
            raise ServiceAuthError(f"нет права {name!r}")


class ServiceTokenSigner:
    """Подписывает короткие токены от имени одного сервиса."""

    def __init__(self, service_id: str, private_key: str, ttl_s: int = DEFAULT_TTL_S) -> None:
        if not service_id:
            raise KeyConfigError("не задано имя сервиса")
        if not private_key:
            raise KeyConfigError(
                f"нет закрытого ключа сервиса {service_id}: "
                "сгенерируйте ключи — python scripts/gen_service_keys.py"
            )
        if not 1 <= ttl_s <= MAX_TTL_S:
            raise KeyConfigError(f"срок токена 1…{MAX_TTL_S} с")
        self.service_id = service_id
        self._key = load_private_key(private_key)
        self.ttl_s = ttl_s

    def sign(
        self,
        audience: str,
        subject: str,
        scope: Iterable[str] = (),
        context: Mapping[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": self.service_id,
            "aud": audience,
            "sub": subject,
            "iat": now,
            "nbf": now - 1,
            "exp": now + self.ttl_s,
            "jti": uuid.uuid4().hex,
            "scope": " ".join(sorted(set(scope))),
        }
        if context:
            payload["ctx"] = dict(context)
        return jwt.encode(payload, self._key, algorithm=ALGORITHM, headers={"kid": self.service_id})

    def header(self, audience: str, subject: str, **kwargs: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.sign(audience, subject, **kwargs)}"}


class ServiceTokenVerifier:
    """Проверяет токены, выданные доверенными сервисами для одного получателя."""

    def __init__(self, audience: str, trusted: Mapping[str, Ed25519PublicKey]) -> None:
        self.audience = audience
        self.trusted = dict(trusted)

    def verify(self, token: str, allowed_issuers: Iterable[str] | None = None) -> ServiceClaims:
        if not self.trusted:
            raise ServiceAuthError("нет доверенных ключей: вход закрыт")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise ServiceAuthError("не JWT") from error
        if header.get("alg") != ALGORITHM:
            raise ServiceAuthError("неверный алгоритм подписи")
        issuer = str(header.get("kid", ""))
        if allowed_issuers is not None and issuer not in set(allowed_issuers):
            raise ServiceAuthError(f"сервису {issuer!r} сюда нельзя")
        key = self.trusted.get(issuer)
        if key is None:
            raise ServiceAuthError(f"неизвестный сервис {issuer!r}")
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                audience=self.audience,
                issuer=issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
            )
        except jwt.PyJWTError as error:
            raise ServiceAuthError(f"токен отклонён: {type(error).__name__}") from error
        if int(payload["exp"]) - int(payload["iat"]) > MAX_TTL_S:
            raise ServiceAuthError("слишком долгий срок токена")
        context = payload.get("ctx") or {}
        if not isinstance(context, dict):
            raise ServiceAuthError("ctx — не объект")
        return ServiceClaims(
            issuer=issuer,
            audience=self.audience,
            subject=str(payload["sub"]),
            scope=frozenset(str(payload.get("scope", "")).split()),
            context=context,
            token_id=str(payload["jti"]),
            expires_at=int(payload["exp"]),
        )


def bearer(header_value: str | None) -> str:
    if not header_value:
        raise ServiceAuthError("нет заголовка Authorization")
    scheme, _, token = header_value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ServiceAuthError("нужен Bearer-токен")
    return token.strip()


# ---------------------------------------------------------------- ASGI


@dataclass(frozen=True)
class ProtectedPath:
    """Префикс пути, кто туда может (iss) и какое право нужно в scope токена."""

    prefix: str
    issuers: frozenset[str]
    scope: str


class ServiceJwtMiddleware:
    """Требует токен сервиса для путей с заданными префиксами; остальные пропускает.

    Проверенные claims кладёт в scope["state"]["service_claims"].
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        verifier: ServiceTokenVerifier,
        protected: tuple[ProtectedPath, ...],
    ) -> None:
        self.app = app
        self.verifier = verifier
        self.protected = protected

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            rule = next((r for r in self.protected if path.startswith(r.prefix)), None)
            if rule is not None:
                try:
                    claims = self.verifier.verify(
                        bearer(_header(scope, b"authorization")), rule.issuers
                    )
                    claims.require_scope(rule.scope)
                except ServiceAuthError:
                    await _unauthorized(send)
                    return
                scope.setdefault("state", {})[SERVICE_CLAIMS_KEY] = claims
        await self.app(scope, receive, send)


def claims_from_scope(scope: Mapping[str, Any]) -> ServiceClaims | None:
    state = scope.get("state") or {}
    claims = state.get(SERVICE_CLAIMS_KEY) if isinstance(state, Mapping) else None
    return claims if isinstance(claims, ServiceClaims) else None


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
