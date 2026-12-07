from app.main import Resources, create_app
from fastapi.testclient import TestClient


def test_health_ok_without_dependencies() -> None:
    client = TestClient(create_app(run_startup=False))
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "backend"
    assert body["version"]


def test_health_503_when_dependency_fails() -> None:
    app = create_app(run_startup=False)

    def broken() -> None:
        raise ConnectionError("db down at 10.0.0.5")

    with TestClient(app) as client:
        app.state.resources = Resources(checks={"postgres": broken, "s3": lambda: None})
        response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "fail"
    assert body["checks"] == {"postgres": "fail: ConnectionError", "s3": "ok"}
    assert "10.0.0.5" not in response.text  # детали ошибки наружу не уходят
