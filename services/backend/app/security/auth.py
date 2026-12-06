"""Пароли (argon2id) и JWT (HS256) — мультиавторизация; owner_id берётся из токена.

Проверка токена: только HS256 (alg=none и чужие алгоритмы отклоняются), обязательные
exp, iat, sub, iss, aud; sub — owner_id в безопасном для ключей формате.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

ALGORITHM = "HS256"
ISSUER = "pptxgen"
AUDIENCE = "pptxgen-api"
_OWNER = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_hasher = PasswordHasher()


class InvalidTokenError(Exception):
    """Токен поддельный, просрочен или неполный (ответ API — 401 без подробностей)."""


@dataclass(frozen=True)
class TokenClaims:
    owner_id: str
    login: str
    expires_at: datetime


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def new_owner_id() -> str:
    return uuid.uuid4().hex


def issue_token(
    owner_id: str, login: str, secret: str, ttl_min: int, now: datetime | None = None
) -> str:
    issued = now or datetime.now(UTC)
    claims = {
        "sub": owner_id,
        "login": login,
        "iat": issued,
        "exp": issued + timedelta(minutes=ttl_min),
        "iss": ISSUER,
        "aud": AUDIENCE,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def decode_token(token: str, secret: str) -> TokenClaims:
    if not secret:
        raise InvalidTokenError("сервер без JWT_SECRET")
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            leeway=5,
        )
    except jwt.PyJWTError as error:
        raise InvalidTokenError(type(error).__name__) from error
    owner_id = str(claims.get("sub", ""))
    if not _OWNER.match(owner_id):
        raise InvalidTokenError("sub")
    return TokenClaims(
        owner_id=owner_id,
        login=str(claims.get("login", "")),
        expires_at=datetime.fromtimestamp(int(claims["exp"]), UTC),
    )
