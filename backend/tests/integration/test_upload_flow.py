"""Загрузка проходит Security Gate и сохраняется в SeaweedFS, задача и документы — в Postgres;
роутер отвечает без моделей. Настоящие Postgres и S3, антивирус — llm-фейк (EICAR)."""

import uuid
from typing import Any

import pytest
from app.adapters.memory import FakeLlmClient
from app.main import create_app, make_filestore
from app.settings import Settings
from attack_files import docx_bytes, eicar_pdf, macro_pptx, pptx_bytes
from fastapi.testclient import TestClient
from pptxgen_contracts.testing import private_key
from pydantic import SecretStr

pytestmark = pytest.mark.integration


@pytest.fixture
def client(pg: Any, s3: Any) -> Any:
    settings = Settings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        app_db_password=SecretStr(pg.app_password),
        s3_endpoint=s3.endpoint,
        s3_access_key=SecretStr(s3.access_key),
        s3_secret_key=SecretStr(s3.secret_key),
        s3_bucket=f"flow-{uuid.uuid4().hex[:8]}",
        jwt_secret=SecretStr("integration-secret-" + "z" * 32),
        service_jwt_private_key=SecretStr(private_key("backend")),
    )
    with TestClient(create_app(settings)) as test_client:
        # Антивирус здесь — фейк (EICAR): цепочка через mcp проверяется отдельно.
        container = test_client.app.state.container  # type: ignore[attr-defined]
        container.llm = FakeLlmClient(container.files)
        test_client.settings = settings  # type: ignore[attr-defined]
        yield test_client


def login(client: TestClient, name: str) -> dict[str, str]:
    client.post("/auth/register", json={"login": name, "password": "password123"})
    token = client.post("/auth/login", json={"login": name, "password": "password123"})
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


def test_upload_is_stored_in_seaweedfs_and_postgres(client: TestClient) -> None:
    user = login(client, f"u{uuid.uuid4().hex[:8]}")
    payload = docx_bytes()  # у zip внутри время создания: сравниваем с теми же байтами
    files = [("files", ("Отчёт.docx", payload, "application/octet-stream"))]
    created = client.post("/jobs", data={"text": "Сделай по отчёту"}, files=files, headers=user)
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["status"], body["scenario"]) == ("queued", "from_docs")

    detail = client.get(f"/jobs/{body['id']}", headers=user).json()
    [document] = detail["documents"]
    assert document["filename"] == "Отчёт.docx"
    # clean после антивируса; если задача уже прошла через llm-фейк — indexed
    assert document["status"] in {"clean", "indexed"}

    store = make_filestore(client.settings)  # type: ignore[attr-defined]
    repo_docs = client.app.state.container.repo.list_documents  # type: ignore[attr-defined]
    me = client.get("/auth/me", headers=user).json()
    [stored] = repo_docs(me["owner_id"], uuid.UUID(body["id"]))
    assert store.get(stored.upload_key) == payload


@pytest.mark.parametrize(
    ("name", "data", "code"),
    [("deck.pptx", macro_pptx(), "macro_enabled"), ("virus.pdf", eicar_pdf(), "infected")],
)
def test_rejected_upload_leaves_nothing(
    client: TestClient, name: str, data: bytes, code: str
) -> None:
    user = login(client, f"u{uuid.uuid4().hex[:8]}")
    before = len(client.get("/jobs", headers=user).json())
    response = client.post(
        "/jobs", data={"text": "Сделай"}, files=[("files", (name, data, "x/y"))], headers=user
    )
    assert response.status_code == 422
    assert response.json()["details"][0]["code"] == code
    assert len(client.get("/jobs", headers=user).json()) == before


def test_idor_with_real_database(client: TestClient) -> None:
    alice, bob = (
        login(client, f"a{uuid.uuid4().hex[:8]}"),
        login(client, f"b{uuid.uuid4().hex[:8]}"),
    )
    files = [("files", ("deck.pptx", pptx_bytes(), "application/octet-stream"))]
    job = client.post("/jobs", data={"text": ""}, files=files, headers=alice).json()
    assert client.get(f"/jobs/{job['id']}", headers=bob).status_code == 404
    reply = client.post(f"/jobs/{job['id']}/reply", json={"text": "x"}, headers=bob)
    assert reply.status_code == 404
    assert client.get(f"/jobs/{job['id']}", headers=alice).json()["status"] == "needs_input"
