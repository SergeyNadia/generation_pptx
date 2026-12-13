"""/health и защита /v1 сервиса models: без токена llm — 401, баз у models нет."""

import pytest
from fastapi.testclient import TestClient
from models_service.main import create_app
from models_service.settings import Settings
from pptxgen_contracts.testing import auth, trusted


@pytest.fixture
def client() -> TestClient:
    settings = Settings(trusted_service_keys=trusted("llm"))
    return TestClient(create_app(settings, run_startup=False))


def test_health_before_start_is_503(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["service"] == "models"


def test_health_ok_without_token_after_start() -> None:
    settings = Settings(trusted_service_keys=trusted("llm"), llm_provider_mode="fake")
    with TestClient(create_app(settings)) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["service"] == "models"
    assert not any(name.startswith("postgres") for name in body["checks"])  # models без базы


def test_v1_requires_service_token(client: TestClient) -> None:
    assert client.post("/v1/tokens", json={}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.post("/v1/tokens", json={}, headers=bad).status_code == 401
    # С верным токеном llm запрос проходит middleware и доходит до маршрутизации.
    ok = client.get("/v1/no-such-route", headers=auth("llm", "models", "alice", ("models",)))
    assert ok.status_code == 404


def test_empty_trust_closes_v1() -> None:
    client = TestClient(create_app(Settings(trusted_service_keys=""), run_startup=False))
    headers = auth("llm", "models", "alice", ("models",))
    assert client.get("/v1/no-such-route", headers=headers).status_code == 401


def test_settings_have_no_database() -> None:
    fields = set(Settings.model_fields)
    assert not {f for f in fields if "db" in f or "langfuse" in f}
