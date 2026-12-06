import pytest
from fastapi.testclient import TestClient
from llm_service.db.models import Base
from llm_service.main import create_app
from llm_service.settings import Settings
from pydantic import SecretStr


@pytest.fixture
def client() -> TestClient:
    settings = Settings(llm_service_token=SecretStr("test-token"))
    return TestClient(create_app(settings, run_startup=False))


def test_health_ok_without_token(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "llm"


def test_v1_requires_service_token(client: TestClient) -> None:
    assert client.get("/v1/usage").status_code == 401
    assert client.get("/v1/usage", headers={"Authorization": "Bearer nope"}).status_code == 401
    # С верным токеном запрос проходит middleware и доходит до маршрутизации.
    ok = client.get("/v1/no-such-route", headers={"Authorization": "Bearer test-token"})
    assert ok.status_code == 404


def test_empty_token_closes_v1() -> None:
    app = create_app(Settings(llm_service_token=SecretStr("")), run_startup=False)
    client = TestClient(app)
    assert client.get("/v1/usage", headers={"Authorization": "Bearer "}).status_code == 401


def test_llm_tables_have_owner_id() -> None:
    assert set(Base.metadata.tables) == {"usage_log"}
    for name, table in Base.metadata.tables.items():
        assert "owner_id" in table.columns, name
        assert not table.columns["owner_id"].nullable


def test_llm_db_url_escapes_password() -> None:
    url = Settings(llm_db_password=SecretStr("a@b:c/d%")).llm_db_url()
    assert url.password == "a@b:c/d%"
    assert url.database == "llm"
    assert url.username == "llm_user"
