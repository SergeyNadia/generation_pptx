"""Этап 2: REST и SSE API backend на фейках портов (без Postgres, S3 и моделей)."""

import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import NewVersion
from app.main import create_app
from app.security.auth import issue_token
from app.settings import Settings
from attack_files import HTML_BYTES, PNG_BYTES, docx_bytes, eicar_pdf, pdf_bytes, pptx_bytes
from fastapi.testclient import TestClient
from pydantic import SecretStr

SECRET = "jwt-secret-for-tests-" + "x" * 32
PPTX_MT = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@dataclass
class Api:
    client: TestClient
    container: Container
    repo: MemoryRepository
    files: MemoryFileStore

    def headers(self, login: str) -> dict[str, str]:
        self.client.post("/auth/register", json={"login": login, "password": "password123"})
        response = self.client.post("/auth/login", json={"login": login, "password": "password123"})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    def owner(self, login: str) -> str:
        user = self.repo.get_user_by_login(login)
        assert user is not None
        return user.owner_id


def make_api(**overrides: Any) -> Api:
    settings = Settings(env="test", jwt_secret=SecretStr(SECRET), **overrides)
    repo, files = MemoryRepository(), MemoryFileStore()
    # этап 2: задачи остаются queued; генерацию проверяют тесты этапа 7 (test_generation_api)
    container = Container(settings, repo, files, FakeModelClient(files), autostart=False)
    app = create_app(settings, run_startup=False, container=container)
    app.state.sse_poll_s = 0.02
    return Api(TestClient(app), container, repo, files)


@pytest.fixture
def api() -> Api:
    return make_api()


@pytest.fixture
def alice(api: Api) -> dict[str, str]:
    return api.headers("alice")


@pytest.fixture
def bob(api: Api) -> dict[str, str]:
    return api.headers("bob")


def submit(
    api: Api, headers: dict[str, str], text: str = "", files: list[tuple[str, bytes]] | None = None
) -> Any:
    multipart = [("files", (name, data, "application/octet-stream")) for name, data in files or []]
    return api.client.post("/jobs", data={"text": text}, files=multipart or None, headers=headers)


# ---------------------------------------------------------------- авторизация


def test_register_login_me(api: Api) -> None:
    created = api.client.post("/auth/register", json={"login": "alice", "password": "password123"})
    assert created.status_code == 201
    token = api.client.post("/auth/login", json={"login": "alice", "password": "password123"})
    me = api.client.get(
        "/auth/me", headers={"Authorization": f"Bearer {token.json()['access_token']}"}
    )
    assert me.json() == {"owner_id": created.json()["owner_id"], "login": "alice"}


def test_duplicate_login_and_bad_password(api: Api) -> None:
    body = {"login": "alice", "password": "password123"}
    assert api.client.post("/auth/register", json=body).status_code == 201
    assert api.client.post("/auth/register", json=body).status_code == 409
    wrong = api.client.post("/auth/login", json={"login": "alice", "password": "wrong-password"})
    unknown = api.client.post("/auth/login", json={"login": "nobody", "password": "password123"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()  # ответ не выдаёт, существует ли логин


@pytest.mark.parametrize(
    "body",
    [
        {"login": "a", "password": "password123"},
        {"login": "alice", "password": "short"},
        {"login": "al ice", "password": "password123"},
    ],
)
def test_register_validation(api: Api, body: dict[str, str]) -> None:
    assert api.client.post("/auth/register", json=body).status_code == 422


def test_registration_can_be_disabled() -> None:
    api = make_api(auth_registration=False)
    response = api.client.post("/auth/register", json={"login": "alice", "password": "password123"})
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/auth/me"),
        ("GET", "/jobs"),
        ("POST", "/jobs"),
        ("GET", f"/jobs/{uuid.uuid4()}"),
        ("GET", f"/jobs/{uuid.uuid4()}/events"),
        ("GET", "/presentations"),
        ("GET", f"/versions/{uuid.uuid4()}/download"),
    ],
)
def test_protected_endpoints_require_token(api: Api, method: str, path: str) -> None:
    assert api.client.request(method, path).status_code == 401
    forged = {"Authorization": "Bearer " + issue_token("someone", "x", "other-secret-" * 4, 60)}
    assert api.client.request(method, path, headers=forged).status_code == 401


# ---------------------------------------------------------------- задачи и роутер


def test_text_only_is_scenario_1(api: Api, alice: dict[str, str]) -> None:
    response = submit(api, alice, "Презентация про рынок EV на 8 слайдов")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["status"], body["scenario"], body["outcome"]) == ("queued", "generate", "generate")
    assert body["question"] is None


def test_nothing_sent(api: Api, alice: dict[str, str]) -> None:
    response = submit(api, alice, "   ")
    assert response.status_code == 400
    assert response.json()["message"] == "Вы ничего не отправили"
    assert api.repo.jobs == {}


def test_only_file_asks_intent_and_reply_continues(api: Api, alice: dict[str, str]) -> None:
    created = submit(api, alice, files=[("deck.pptx", pptx_bytes())]).json()
    assert (created["status"], created["question"]) == ("needs_input", "Что сделать с файлом?")
    answered = api.client.post(
        f"/jobs/{created['id']}/reply", json={"text": "Замени заголовок слайда 1"}, headers=alice
    )
    assert answered.status_code == 200
    assert (answered.json()["status"], answered.json()["scenario"]) == ("queued", "edit")
    again = api.client.post(f"/jobs/{created['id']}/reply", json={"text": "ещё"}, headers=alice)
    assert again.status_code == 409


@pytest.mark.parametrize(
    ("files", "scenario"),
    [
        ([("deck.pptx", pptx_bytes())], "edit"),
        ([("report.docx", docx_bytes())], "from_docs"),
        ([("scan.png", PNG_BYTES)], "from_docs"),
    ],
)
def test_text_with_files(
    api: Api, alice: dict[str, str], files: list[tuple[str, bytes]], scenario: str
) -> None:
    body = submit(api, alice, "Сделай по этому", files).json()
    assert (body["status"], body["scenario"]) == ("queued", scenario)
    assert len(body["documents"]) == 1
    stored = api.repo.list_documents(api.owner("alice"), uuid.UUID(body["id"]))
    assert api.files.exists(stored[0].upload_key)
    assert stored[0].upload_key.startswith(f"uploads/{api.owner('alice')}/{body['id']}/")


def test_pdf_question_and_choice(api: Api, alice: dict[str, str]) -> None:
    created = submit(api, alice, "Сделай слайды", [("file.pdf", pdf_bytes())]).json()
    assert created["outcome"] == "ask_pdf_html"
    answered = api.client.post(
        f"/jobs/{created['id']}/reply", json={"choice": "rebuild"}, headers=alice
    ).json()
    assert (answered["status"], answered["outcome"], answered["scenario"]) == (
        "queued",
        "rebuild",
        "from_docs",
    )


def test_gate_rejection_stores_nothing(api: Api, alice: dict[str, str]) -> None:
    response = submit(api, alice, "Сделай", [("ok.pdf", pdf_bytes()), ("macro.pptm", pptx_bytes())])
    assert response.status_code == 422
    assert response.json()["details"] == [
        {
            "filename": "macro.pptm",
            "code": "macro_enabled",
            "message": "Файлы с макросами не принимаются",
        }
    ]
    assert api.files.objects == {}
    assert api.repo.jobs == {}


def test_infected_file_is_deleted(api: Api, alice: dict[str, str]) -> None:
    response = submit(
        api, alice, "Сделай", [("clean.html", HTML_BYTES), ("virus.pdf", eicar_pdf())]
    )
    assert response.status_code == 422
    assert [d["code"] for d in response.json()["details"]] == ["infected"]
    assert api.files.objects == {}  # и заражённый, и чистый файл удалены из карантина
    assert api.repo.jobs == {}


def test_duplicate_files_in_request_stored_once(api: Api, alice: dict[str, str]) -> None:
    body = submit(api, alice, "Сделай", [("a.docx", docx_bytes()), ("b.docx", docx_bytes())]).json()
    assert len(body["documents"]) == 1
    assert len(api.files.objects) == 1


def test_text_too_long(api: Api, alice: dict[str, str]) -> None:
    response = submit(api, alice, "я" * 4001)
    assert (response.status_code, response.json()["code"]) == (422, "text_too_long")


def test_request_body_limits(api: Api, alice: dict[str, str]) -> None:
    limit = api.container.settings.max_request_bytes
    too_big = api.client.post(
        "/jobs",
        content=b"x",
        headers={
            **alice,
            "Content-Length": str(limit + 1),
            "Content-Type": "multipart/form-data; boundary=x",
        },
    )
    assert too_big.status_code == 413


def test_list_and_get_jobs(api: Api, alice: dict[str, str]) -> None:
    first = submit(api, alice, "первая").json()
    second = submit(api, alice, "вторая").json()
    listed = api.client.get("/jobs", headers=alice).json()
    assert [j["id"] for j in listed] == [second["id"], first["id"]]
    detail = api.client.get(f"/jobs/{first['id']}", headers=alice).json()
    assert detail["request_text"] == "первая"


# ---------------------------------------------------------------- SSE


def test_sse_streams_status_changes_until_terminal(api: Api, alice: dict[str, str]) -> None:
    job = submit(api, alice, "Презентация").json()
    owner, job_id = api.owner("alice"), uuid.UUID(job["id"])

    def engine() -> None:
        time.sleep(0.15)
        api.repo.update_job(owner, job_id, status="running")
        time.sleep(0.15)
        api.repo.update_job(owner, job_id, status="succeeded")

    worker = threading.Thread(target=engine)
    worker.start()
    statuses: list[str] = []
    events: list[str] = []
    with api.client.stream("GET", f"/jobs/{job_id}/events", headers=alice) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            if line.startswith("event: "):
                events.append(line.removeprefix("event: "))
            if line.startswith("data: ") and '"status":"' in line:
                status = line.split('"status":"')[1].split('"')[0]
                if not statuses or statuses[-1] != status:
                    statuses.append(status)
    worker.join()
    assert statuses == ["queued", "running", "succeeded"]
    assert events[-1] == "end"


# ---------------------------------------------------------------- презентации, версии, ссылки


@pytest.fixture
def deck(api: Api, alice: dict[str, str]) -> dict[str, Any]:
    owner = api.owner("alice")
    presentation = api.repo.create_presentation(owner, "Доклад")
    key1 = f"versions/{owner}/{presentation.id}/v1.pptx"
    key2 = f"versions/{owner}/{presentation.id}/v2.pptx"
    api.files.put(key1, pptx_bytes(), PPTX_MT)
    api.files.put(key2, pptx_bytes(3), PPTX_MT)
    v1 = api.repo.add_version(owner, presentation.id, NewVersion(file_key=key1, slide_count=2))
    v2 = api.repo.add_version(
        owner, presentation.id, NewVersion(file_key=key2, parent_version_id=v1.id, slide_count=3)
    )
    return {"presentation": presentation.id, "v1": v1.id, "v2": v2.id}


def test_presentation_versions_rollback_and_download(
    api: Api, alice: dict[str, str], deck: dict[str, Any]
) -> None:
    listed = api.client.get("/presentations", headers=alice).json()
    assert [p["id"] for p in listed] == [str(deck["presentation"])]
    detail = api.client.get(f"/presentations/{deck['presentation']}", headers=alice).json()
    assert [v["version_no"] for v in detail["versions"]] == [1, 2]
    assert detail["current_version_id"] == str(deck["v2"])
    rolled = api.client.post(
        f"/presentations/{deck['presentation']}/rollback",
        json={"version_id": str(deck["v1"])},
        headers=alice,
    ).json()
    assert rolled["current_version_id"] == str(deck["v1"])
    assert [v["is_current"] for v in rolled["versions"]] == [True, False]
    link = api.client.get(f"/versions/{deck['v1']}/download", headers=alice).json()
    assert link == {"url": f"/versions/{deck['v1']}/file"}
    response = api.client.get(link["url"], headers=alice)
    assert response.status_code == 200
    assert "v1.pptx" in response.headers["content-disposition"]


# ---------------------------------------------------------------- изоляция по owner_id (IDOR)


@pytest.fixture
def alice_job(api: Api, alice: dict[str, str]) -> str:
    return str(submit(api, alice, files=[("deck.pptx", pptx_bytes())]).json()["id"])


def idor_requests(job: str, deck: dict[str, Any]) -> list[tuple[str, str, dict[str, Any] | None]]:
    return [
        ("GET", f"/jobs/{job}", None),
        ("GET", f"/jobs/{job}/documents", None),
        ("GET", f"/jobs/{job}/events", None),
        ("POST", f"/jobs/{job}/reply", {"text": "Замени заголовок"}),
        ("GET", f"/presentations/{deck['presentation']}", None),
        (
            "POST",
            f"/presentations/{deck['presentation']}/rollback",
            {"version_id": str(deck["v1"])},
        ),
        ("GET", f"/versions/{deck['v1']}/download", None),
        ("GET", f"/versions/{deck['v1']}/file", None),
        ("GET", f"/versions/{deck['v1']}/previews/1", None),
    ]


def test_other_user_gets_404_everywhere(
    api: Api, alice: dict[str, str], bob: dict[str, str], alice_job: str, deck: dict[str, Any]
) -> None:
    for method, path, body in idor_requests(alice_job, deck):
        response = api.client.request(method, path, json=body, headers=bob)
        assert response.status_code == 404, f"{method} {path}: {response.status_code}"
    # и ничего не изменилось у владельца
    job = api.repo.get_job(api.owner("alice"), uuid.UUID(alice_job))
    assert job is not None
    assert job.status == "needs_input"
    presentation = api.repo.get_presentation(api.owner("alice"), deck["presentation"])
    assert presentation is not None
    assert presentation.current_version_id == deck["v2"]


def test_lists_do_not_leak(
    api: Api, alice: dict[str, str], bob: dict[str, str], alice_job: str, deck: dict[str, Any]
) -> None:
    assert api.client.get("/jobs", headers=bob).json() == []
    assert api.client.get("/presentations", headers=bob).json() == []


def test_rollback_to_version_of_other_presentation(
    api: Api, alice: dict[str, str], deck: dict[str, Any]
) -> None:
    other = api.repo.create_presentation(api.owner("alice"), "Другая")
    response = api.client.post(
        f"/presentations/{other.id}/rollback", json={"version_id": str(deck["v1"])}, headers=alice
    )
    assert response.status_code == 404


def test_cors_allows_frontend_origin(api: Api) -> None:
    response = api.client.options(
        "/jobs",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"
    evil = api.client.options(
        "/jobs", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"}
    )
    assert "access-control-allow-origin" not in evil.headers


@pytest.fixture(autouse=True)
def _no_threads_left() -> Iterator[None]:
    yield
    assert threading.active_count() < 50
