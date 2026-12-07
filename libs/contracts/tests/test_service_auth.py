"""JWT между сервисами (замечание п. 4): подпись Ed25519, получатель, срок, права."""

import asyncio
import time
from typing import Any

import jwt
import pytest
from pptxgen_contracts.service_auth import (
    MAX_TTL_S,
    KeyConfigError,
    ProtectedPath,
    ServiceAuthError,
    ServiceJwtMiddleware,
    ServiceTokenSigner,
    ServiceTokenVerifier,
    claims_from_scope,
    generate_keypair,
    load_private_key,
    parse_trusted_keys,
    public_key_of,
)

BACKEND_PRIV, BACKEND_PUB = generate_keypair()
MCP_PRIV, MCP_PUB = generate_keypair()


def verifier(audience: str = "mcp", **trusted: str) -> ServiceTokenVerifier:
    return ServiceTokenVerifier(audience, parse_trusted_keys(trusted or {"backend": BACKEND_PUB}))


def test_roundtrip_carries_subject_scope_and_context() -> None:
    signer = ServiceTokenSigner("backend", BACKEND_PRIV)
    token = signer.sign("mcp", "user-1", scope=["tools", "llm"], context={"run_id": "r1"})
    claims = verifier().verify(token)
    assert claims.issuer == "backend"
    assert claims.subject == "user-1"
    assert claims.scope == {"tools", "llm"}
    assert claims.context == {"run_id": "r1"}
    claims.require_scope("tools")
    with pytest.raises(ServiceAuthError):
        claims.require_scope("authz")


def test_public_key_matches_private() -> None:
    assert public_key_of(BACKEND_PRIV) == BACKEND_PUB


def test_wrong_audience_is_rejected() -> None:
    token = ServiceTokenSigner("backend", BACKEND_PRIV).sign("llm", "user-1")
    with pytest.raises(ServiceAuthError):
        verifier("mcp").verify(token)


def test_key_of_other_service_is_rejected() -> None:
    # mcp подписывает своим ключом, но выдаёт себя за backend
    forged = ServiceTokenSigner("backend", MCP_PRIV).sign("mcp", "user-1")
    with pytest.raises(ServiceAuthError):
        verifier().verify(forged)


def test_unknown_issuer_and_issuer_filter() -> None:
    token = ServiceTokenSigner("mcp", MCP_PRIV).sign("backend", "svc")
    with pytest.raises(ServiceAuthError, match="неизвестный"):
        verifier("backend").verify(token)
    trusted = verifier("backend", backend=BACKEND_PUB, mcp=MCP_PUB)
    assert trusted.verify(token).issuer == "mcp"
    with pytest.raises(ServiceAuthError, match="нельзя"):
        trusted.verify(token, allowed_issuers={"backend"})


def test_expired_token_is_rejected() -> None:
    now = int(time.time())
    payload = {
        "iss": "backend",
        "aud": "mcp",
        "sub": "u",
        "iat": now - 120,
        "exp": now - 60,
        "jti": "x",
    }
    token = jwt.encode(
        payload, load_private_key(BACKEND_PRIV), algorithm="EdDSA", headers={"kid": "backend"}
    )
    with pytest.raises(ServiceAuthError):
        verifier().verify(token)


def test_long_lived_token_is_rejected() -> None:
    now = int(time.time())
    payload = {
        "iss": "backend",
        "aud": "mcp",
        "sub": "u",
        "iat": now,
        "exp": now + MAX_TTL_S + 60,
        "jti": "x",
    }
    token = jwt.encode(
        payload, load_private_key(BACKEND_PRIV), algorithm="EdDSA", headers={"kid": "backend"}
    )
    with pytest.raises(ServiceAuthError, match="срок"):
        verifier().verify(token)


@pytest.mark.parametrize("alg", ["HS256", "none"])
def test_other_algorithms_are_rejected(alg: str) -> None:
    now = int(time.time())
    payload = {"iss": "backend", "aud": "mcp", "sub": "u", "iat": now, "exp": now + 30, "jti": "x"}
    key: Any = BACKEND_PUB if alg == "HS256" else None  # атака «открытый ключ как HMAC-секрет»
    token = jwt.encode(payload, key, algorithm=alg, headers={"kid": "backend"})
    with pytest.raises(ServiceAuthError):
        verifier().verify(token)


def test_tampered_payload_is_rejected() -> None:
    token = ServiceTokenSigner("backend", BACKEND_PRIV).sign("mcp", "user-1")
    head, body, sig = token.split(".")
    other = ServiceTokenSigner("backend", BACKEND_PRIV).sign("mcp", "user-2").split(".")[1]
    with pytest.raises(ServiceAuthError):
        verifier().verify(f"{head}.{other}.{sig}")
    assert body != other


def test_empty_trust_closes_everything() -> None:
    token = ServiceTokenSigner("backend", BACKEND_PRIV).sign("mcp", "u")
    with pytest.raises(ServiceAuthError, match="закрыт"):
        ServiceTokenVerifier("mcp", {}).verify(token)


def test_key_config_errors() -> None:
    with pytest.raises(KeyConfigError, match="gen_service_keys"):
        ServiceTokenSigner("backend", "")
    with pytest.raises(KeyConfigError):
        parse_trusted_keys("backend")
    with pytest.raises(KeyConfigError):
        parse_trusted_keys({"backend": "AAAA"})
    assert parse_trusted_keys("backend:,worker:") == {}  # ключ ещё не сгенерирован


def _run(app: Any, path: str, headers: list[tuple[bytes, bytes]]) -> tuple[int, Any]:
    seen: dict[str, Any] = {}

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen["claims"] = claims_from_scope(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = ServiceJwtMiddleware(
        inner,
        verifier=verifier(),
        protected=(ProtectedPath("/mcp", frozenset({"backend"}), "tools"),),
    )
    sent: list[Any] = []

    async def receive() -> Any:
        return {"type": "http.request", "body": b""}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {"type": "http", "path": path, "headers": headers}
    asyncio.run(middleware(scope, receive, send))
    return int(sent[0]["status"]), seen.get("claims")


def test_middleware_protects_prefix_and_checks_scope() -> None:
    signer = ServiceTokenSigner("backend", BACKEND_PRIV)
    good = signer.sign("mcp", "u1", scope=["tools"])
    status, claims = _run(None, "/mcp", [(b"authorization", f"Bearer {good}".encode())])
    assert status == 200
    assert claims.subject == "u1"
    no_scope = signer.sign("mcp", "u1", scope=["llm"])
    assert _run(None, "/mcp", [(b"authorization", f"Bearer {no_scope}".encode())])[0] == 401
    assert _run(None, "/mcp", [])[0] == 401
    assert _run(None, "/health", [])[0] == 200
