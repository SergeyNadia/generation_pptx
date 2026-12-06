import pytest
from pptxgen_contracts import HealthResponse, bearer_token_matches
from pydantic import ValidationError


def test_health_response_roundtrip() -> None:
    payload = {"status": "ok", "service": "backend", "version": "0.1.0", "checks": {}}
    assert HealthResponse.model_validate(payload).model_dump() == payload


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "good", "service": "backend", "version": "1"},
        {"status": "ok", "service": "qdrant", "version": "1"},
        {"status": "ok", "service": "llm", "version": "1", "unexpected": True},
    ],
)
def test_health_response_rejects_invalid(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HealthResponse.model_validate(payload)


@pytest.mark.parametrize(
    ("header", "expected", "ok"),
    [
        ("Bearer s3cret", "s3cret", True),
        ("bearer s3cret", "s3cret", True),
        ("Bearer wrong", "s3cret", False),
        ("Basic s3cret", "s3cret", False),
        ("Bearer ", "s3cret", False),
        (None, "s3cret", False),
        ("Bearer s3cret", "", False),  # пустой ожидаемый токен: закрыто для всех
        ("", "", False),
    ],
)
def test_bearer_token_matches(header: str | None, expected: str, ok: bool) -> None:
    assert bearer_token_matches(header, expected) is ok
