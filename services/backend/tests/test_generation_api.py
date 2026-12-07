"""Этап 7, e2e в режиме fake: сценарии 1 и 3 выдают .pptx через API.

POST /jobs → роутер → граф генерации (сразу, InlineQueue) → GET /jobs/{id} →
GET /presentations/{id} → GET /versions/{id}/file (файл отдаёт backend). Плюс отказ
по бюджету и продолжение упавшей задачи через POST /jobs/{id}/resume.
"""

from typing import Any

from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import BudgetExceededError, RunContext
from app.core.pptx_builder import describe
from app.main import create_app
from app.settings import Settings
from attack_files import pdf_bytes
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts.llm_api import ChatResponse
from pydantic import SecretStr

REPORT = (
    "Выручка компании за 2025 год выросла на двенадцать процентов благодаря продажам в регионах. "
    "Склад в Казани введён в эксплуатацию, время доставки по Поволжью сократилось до двух дней. "
    "Текучесть персонала сократилась с восемнадцати до одиннадцати процентов."
)


class Flaky(FakeModelClient):
    def __init__(self, files: MemoryFileStore) -> None:
        super().__init__(files)
        self.fail_slide: int | None = None

    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        if self.fail_slide is not None and ctx.step == f"slide:{self.fail_slide}":
            self.fail_slide = None
            raise BudgetExceededError("бюджет запуска 0.20 USD исчерпан")
        return super().chat(ctx, role, messages, **kw)


def make() -> tuple[TestClient, Container, dict[str, str]]:
    settings = Settings(env="test", jwt_secret=SecretStr("s" * 40))
    files = MemoryFileStore()
    container = Container(
        settings, MemoryRepository(), files, Flaky(files), checkpointer=InMemorySaver()
    )
    client = TestClient(create_app(settings, run_startup=False, container=container))
    client.post("/auth/register", json={"login": "alice", "password": "password123"})
    token = client.post("/auth/login", json={"login": "alice", "password": "password123"})
    return client, container, {"Authorization": f"Bearer {token.json()['access_token']}"}


def download(
    client: TestClient, container: Container, headers: dict[str, str], job: dict[str, Any]
) -> list[dict[str, Any]]:
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    link = client.get(f"/versions/{presentation['current_version_id']}/download", headers=headers)
    assert link.status_code == 200
    url = link.json()["url"]
    assert url == f"/versions/{presentation['current_version_id']}/file"
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    return describe(response.content)


def test_scenario_1_via_api() -> None:
    client, container, headers = make()
    created = client.post(
        "/jobs", data={"text": "Презентация про кофе на 5 слайдов"}, headers=headers
    )
    assert created.status_code == 201
    job = client.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["scenario"] == "generate"
    deck = download(client, container, headers, job)
    assert len(deck) == 5
    assert all(not slide["placeholders"] or slide["title"] for slide in deck)


def test_scenario_3_via_api() -> None:
    client, container, headers = make()
    body = b"BT /F1 12 Tf (" + REPORT.encode() + b") Tj ET"
    created = client.post(
        "/jobs",
        data={"text": "Сделай презентацию по документу про выручку на 3 слайда"},
        files=[("files", ("report.pdf", pdf_bytes(body), "application/pdf"))],
        headers=headers,
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    job = client.get(f"/jobs/{job_id}", headers=headers).json()
    assert job["scenario"] == "from_docs"
    assert job["status"] == "succeeded", job["error"]
    documents = client.get(f"/jobs/{job_id}/documents", headers=headers).json()
    assert [d["status"] for d in documents] == ["indexed"]
    assert documents[0]["language"] == "ru"
    assert len(download(client, container, headers, job)) == 3


def test_budget_exceeded_then_resume_from_checkpoint() -> None:
    client, container, headers = make()
    container.models.fail_slide = 2  # type: ignore[attr-defined]
    created = client.post("/jobs", data={"text": "Доклад на 3 слайда"}, headers=headers).json()
    failed = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert failed["status"] == "failed"
    assert failed["error"].startswith("budget_exceeded")
    assert failed["presentation_id"] is None
    resumed = client.post(f"/jobs/{created['id']}/resume", headers=headers)
    assert resumed.status_code == 200
    done = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert done["status"] == "succeeded", done["error"]
    assert len(download(client, container, headers, done)) == 3
    again = client.post(f"/jobs/{created['id']}/resume", headers=headers)
    assert again.status_code == 409


def test_other_user_cannot_resume_or_see_result() -> None:
    client, _, headers = make()
    created = client.post("/jobs", data={"text": "Доклад на 2 слайда"}, headers=headers).json()
    client.post("/auth/register", json={"login": "mallory", "password": "password123"})
    token = client.post("/auth/login", json={"login": "mallory", "password": "password123"})
    other = {"Authorization": f"Bearer {token.json()['access_token']}"}
    assert client.post(f"/jobs/{created['id']}/resume", headers=other).status_code == 404
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert client.get(f"/presentations/{job['presentation_id']}", headers=other).status_code == 404


def test_engine_parameter_selects_deep_agent() -> None:
    from test_agent import HAPPY, ScriptedAgentModel

    client, container, headers = make()
    container.agent_model = lambda ctx: ScriptedAgentModel(messages=iter(list(HAPPY)))
    created = client.post(
        "/jobs", data={"text": "Доклад на 2 слайда", "engine": "agent"}, headers=headers
    )
    assert created.status_code == 201
    assert created.json()["engine"] == "agent"
    job = client.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    assert len(download(client, container, headers, job)) == 2
    bad = client.post("/jobs", data={"text": "x", "engine": "magic"}, headers=headers)
    assert bad.status_code == 422


def test_previews_links_and_isolation() -> None:
    client, _, headers = make()
    created = client.post("/jobs", data={"text": "Доклад на 3 слайда"}, headers=headers).json()
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    [version] = presentation["versions"]
    assert version["preview_count"] == 3
    assert version["warnings"] == []
    previews = client.get(f"/versions/{version['id']}/previews", headers=headers)
    assert previews.status_code == 200
    urls = previews.json()["urls"]
    assert len(urls) == 3
    for number, url in enumerate(urls, start=1):
        assert url == f"/versions/{version['id']}/previews/{number}"
        image = client.get(url, headers=headers)
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.content.startswith(b"\x89PNG")
        assert "immutable" in image.headers["cache-control"]
        cached = client.get(url, headers={**headers, "If-None-Match": image.headers["etag"]})
        assert cached.status_code == 304
    assert client.get(f"/versions/{version['id']}/previews/4", headers=headers).status_code == 404
    client.post("/auth/register", json={"login": "eve", "password": "password123"})
    token = client.post("/auth/login", json={"login": "eve", "password": "password123"})
    other = {"Authorization": f"Bearer {token.json()['access_token']}"}
    for path in ("previews", "previews/1", "download", "file"):
        assert client.get(f"/versions/{version['id']}/{path}", headers=other).status_code == 404
