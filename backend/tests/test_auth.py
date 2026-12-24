"""Этап 2: пароли и JWT (подделка, срок, алгоритм, аудитория), проверка секретов при старте."""

import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from app.security.auth import (
    InvalidTokenError,
    decode_token,
    hash_password,
    issue_token,
    new_owner_id,
    verify_password,
)
from app.settings import Settings
from pptxgen_contracts.testing import private_key
from pydantic import SecretStr

SECRET = "s" * 48


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("correct horse battery")
    assert hashed.startswith("$argon2id$")
    assert verify_password(hashed, "correct horse battery")
    assert not verify_password(hashed, "wrong")
    assert not verify_password("not-a-hash", "x")


def test_token_roundtrip() -> None:
    token = issue_token("owner1", "alice", SECRET, ttl_min=60)
    claims = decode_token(token, SECRET)
    assert (claims.owner_id, claims.login) == ("owner1", "alice")


def test_expired_token_rejected() -> None:
    past = datetime.now(UTC) - timedelta(hours=2)
    token = issue_token("owner1", "alice", SECRET, ttl_min=60, now=past)
    with pytest.raises(InvalidTokenError):
        decode_token(token, SECRET)


def test_token_with_other_secret_rejected() -> None:
    token = issue_token("owner1", "alice", "x" * 48, ttl_min=60)
    with pytest.raises(InvalidTokenError):
        decode_token(token, SECRET)


def test_tampered_payload_rejected() -> None:
    header, _payload, signature = issue_token("owner1", "alice", SECRET, ttl_min=60).split(".")
    forged_payload = jwt.utils.base64url_encode(b'{"sub":"victim","exp":9999999999}').decode()
    with pytest.raises(InvalidTokenError):
        decode_token(f"{header}.{forged_payload}.{signature}", SECRET)


def test_alg_none_rejected() -> None:
    now = int(time.time())
    claims = {"sub": "victim", "iat": now, "exp": now + 600, "iss": "pptxgen", "aud": "pptxgen-api"}
    unsigned = jwt.encode(claims, key=None, algorithm="none")
    with pytest.raises(InvalidTokenError):
        decode_token(unsigned, SECRET)


@pytest.mark.parametrize(
    "override", [{"aud": "other"}, {"iss": "evil"}, {"sub": ""}, {"sub": "../x"}]
)
def test_wrong_claims_rejected(override: dict[str, str]) -> None:
    now = int(time.time())
    claims = {"sub": "owner1", "iat": now, "exp": now + 600, "iss": "pptxgen", "aud": "pptxgen-api"}
    token = jwt.encode({**claims, **override}, SECRET, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_token(token, SECRET)


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "Bearer x"])
def test_garbage_token_rejected(garbage: str) -> None:
    with pytest.raises(InvalidTokenError):
        decode_token(garbage, SECRET)


def test_owner_ids_are_unique_and_key_safe() -> None:
    ids = {new_owner_id() for _ in range(100)}
    assert len(ids) == 100
    assert all(i.isalnum() and len(i) == 32 for i in ids)


# ---------------------------------------------------------------- секреты при старте


def test_weak_secrets_listed() -> None:
    settings = Settings(
        jwt_secret=SecretStr("change-me"),
        app_db_password=SecretStr("strong-password-123"),
        s3_secret_key=SecretStr("change-me"),
    )
    weak = settings.weak_secrets()
    assert "JWT_SECRET" in weak
    assert "S3_SECRET_KEY" in weak
    assert "APP_DB_PASSWORD" not in weak


KEY = SecretStr(private_key("backend"))


def test_prod_refuses_weak_secrets() -> None:
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings(
            env="prod", jwt_secret=SecretStr("short"), service_jwt_private_key=KEY
        ).check_secrets()


def test_service_key_is_required_everywhere() -> None:
    """Без закрытого ключа сервиса mcp не примет ни одного вызова — не стартуем."""
    with pytest.raises(RuntimeError, match="gen_service_keys"):
        Settings(env="dev", jwt_secret=SecretStr("x" * 40)).check_secrets()


def test_worker_does_not_need_user_jwt_secret() -> None:
    worker = Settings(env="dev", jwt_secret=SecretStr(""), service_jwt_private_key=KEY)
    assert "JWT_SECRET" not in worker.check_secrets(issues_tokens=False)


def test_worker_ignores_s3_placeholders_in_prod() -> None:
    """Воркеру S3_* не передаются (compose): заглушки по умолчанию не мешают старту в prod."""
    worker = Settings(
        env="prod",
        jwt_secret=SecretStr(""),
        service_jwt_private_key=KEY,
        app_db_password=SecretStr("x" * 32),
        s3_access_key=SecretStr("change-me"),
        s3_secret_key=SecretStr("change-me"),
    )
    assert worker.check_secrets(issues_tokens=False) == []


def test_empty_jwt_secret_refused_everywhere() -> None:
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings(env="dev", jwt_secret=SecretStr("")).check_secrets()


def test_dev_allows_weak_secrets_with_warning() -> None:
    warnings = Settings(
        env="dev", jwt_secret=SecretStr("change-me"), service_jwt_private_key=KEY
    ).check_secrets()
    assert "JWT_SECRET" in warnings
