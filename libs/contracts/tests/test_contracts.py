import pytest
from pptxgen_contracts import HealthResponse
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
