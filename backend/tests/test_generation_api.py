"""Сценарии через API backend при llm-фейке (уровень 2): POST /jobs → задача в llm → итог.

backend: роутер, запуск задачи в llm (POST /v1/jobs, здесь FakeLlmClient), запись итога из
потока событий (версии, PNG, slide_sources, статусы документов, расход), отдача .pptx и PNG.
Генерацию проверяют тесты llm, сквозную цепочку сервисов — tests/inprocess.
"""

import io
import re
import uuid
import zipfile
from typing import Any

from app.adapters.memory import FakeLlmClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import RunContext
from app.main import create_app
from app.settings import Settings
from attack_files import pdf_bytes
from fastapi.testclient import TestClient
from pptxgen_contracts.engine_api import JobError, JobEvent, JobRequest
from pydantic import SecretStr

REPORT = (
    "Выручка компании за 2025 год выросла на двенадцать процентов благодаря продажам в регионах. "
    "Склад в Казани введён в эксплуатацию, время доставки по Поволжью сократилось до двух дней."
)


def make(llm: FakeLlmClient | None = None) -> tuple[TestClient, Container, dict[str, str]]:
    settings = Settings(env="test", jwt_secret=SecretStr("s" * 40))
    files = MemoryFileStore()
    container = Container(settings, MemoryRepository(), files, llm or FakeLlmClient(files))
    if llm is not None:
        llm.files = files
    client = TestClient(create_app(settings, run_startup=False, container=container))
    client.post("/auth/register", json={"login": "alice", "password": "password123"})
    token = client.post("/auth/login", json={"login": "alice", "password": "password123"})
    return client, container, {"Authorization": f"Bearer {token.json()['access_token']}"}


def login(client: TestClient, name: str) -> dict[str, str]:
    client.post("/auth/register", json={"login": name, "password": "password123"})
    token = client.post("/auth/login", json={"login": name, "password": "password123"})
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


def titles(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = sorted(
            (n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.findall(r"\d+", n)[0]),
        )
        return [re.sub(r"<[^>]+>", "", archive.read(n).decode()).strip() for n in names]


def download(client: TestClient, headers: dict[str, str], job: dict[str, Any]) -> list[str]:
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
    return titles(response.content)


def requests(container: Container) -> list[tuple[RunContext, JobRequest]]:
    calls = container.llm.calls  # type: ignore[attr-defined]
    return [(c["ctx"], c["request"]) for name, c in calls if name == "run_job"]


def test_scenario_1_via_api() -> None:
    client, container, headers = make()
    created = client.post(
        "/jobs", data={"text": "Презентация про кофе на 5 слайдов"}, headers=headers
    )
    assert created.status_code == 201
    job = client.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    assert job["scenario"] == "generate"
    assert len(download(client, headers, job)) == 5
    assert job["cost_usd"] == "0.0042"  # итог расхода из события llm
    [(ctx, request)] = requests(container)
    job_id = uuid.UUID(created.json()["id"])
    assert ctx.job_id == job_id
    assert request.presentation_id == uuid.uuid5(job_id, "presentation")  # id выдаёт backend
    assert request.version_id == uuid.uuid5(job_id, "version")
    assert ctx.budget_usd == container.settings.budget_usd


def test_scenario_3_via_api() -> None:
    client, container, headers = make()
    created = client.post(
        "/jobs",
        data={"text": "Сделай презентацию по документу про выручку на 3 слайда"},
        files=[("files", ("report.pdf", pdf_bytes(REPORT.encode()), "application/pdf"))],
        headers=headers,
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    job = client.get(f"/jobs/{job_id}", headers=headers).json()
    assert job["scenario"] == "from_docs"
    assert job["status"] == "succeeded", job["error"]
    documents = client.get(f"/jobs/{job_id}/documents", headers=headers).json()
    assert [d["status"] for d in documents] == ["indexed"]  # событие document от llm
    assert documents[0]["language"] == "ru"
    assert len(download(client, headers, job)) == 3
    [(_, request)] = requests(container)
    [document] = request.documents
    assert document.upload_key.startswith("uploads/")
    scans = [c for name, c in container.llm.calls if name == "scan_file"]  # type: ignore[attr-defined]
    assert [s["key"] for s in scans] == [document.upload_key]  # антивирус — через llm → mcp


def test_rejected_documents_get_reason() -> None:
    client, _, headers = make()
    created = client.post(
        "/jobs",
        data={"text": "Сделай презентацию по документу"},
        files=[("files", ("empty.pdf", pdf_bytes(b"x"), "application/pdf"))],
        headers=headers,
    ).json()
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert (job["status"], job["error"].split(":")[0]) == ("failed", "no_usable_documents")
    [document] = client.get(f"/jobs/{created['id']}/documents", headers=headers).json()
    assert (document["status"], document["reject_reason"]) == ("rejected", "no_text")
    assert document["reject_message"] == "скан без распознанного текста"


def test_budget_exceeded_then_resume_same_job() -> None:
    files = MemoryFileStore()
    llm = FakeLlmClient(files)
    client, container, headers = make(llm)
    llm.failure = JobError(code="budget_exceeded", message="бюджет запуска 0.20 USD исчерпан")
    created = client.post("/jobs", data={"text": "Доклад на 3 слайда"}, headers=headers).json()
    failed = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert failed["status"] == "failed"
    assert failed["error"].startswith("budget_exceeded")
    assert failed["presentation_id"] is None
    llm.failure = None
    resumed = client.post(f"/jobs/{created['id']}/resume", headers=headers)
    assert resumed.status_code == 200
    done = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert done["status"] == "succeeded", done["error"]
    assert len(download(client, headers, done)) == 3
    first, second = requests(container)
    assert first[0].run_id == second[0].run_id  # тот же запуск: бюджет и чекпоинт — общие
    assert first[1] == second[1]  # те же id презентации и версии
    assert client.post(f"/jobs/{created['id']}/resume", headers=headers).status_code == 409


def test_other_user_cannot_resume_or_see_result() -> None:
    client, _, headers = make()
    created = client.post("/jobs", data={"text": "Доклад на 2 слайда"}, headers=headers).json()
    other = login(client, "mallory")
    assert client.post(f"/jobs/{created['id']}/resume", headers=other).status_code == 404
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert client.get(f"/presentations/{job['presentation_id']}", headers=other).status_code == 404


def test_engine_parameter_goes_to_llm() -> None:
    client, container, headers = make()
    created = client.post(
        "/jobs", data={"text": "Доклад на 2 слайда", "engine": "agent"}, headers=headers
    )
    assert created.status_code == 201
    assert created.json()["engine"] == "agent"
    job = client.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    [(_, request)] = requests(container)
    assert request.engine == "agent"
    bad = client.post("/jobs", data={"text": "x", "engine": "magic"}, headers=headers)
    assert bad.status_code == 422


class Rogue(FakeLlmClient):
    """llm вернул ключ версии чужого владельца — backend не должен его сохранить."""

    def run_job(self, ctx: RunContext, request: JobRequest) -> Any:
        for event in super().run_job(ctx, request):
            if event.type == "result" and event.result is not None:
                version = event.result.versions[0]
                version.file_key = version.file_key.replace(ctx.owner_id, "bob", 1)
                event = JobEvent(type="result", result=event.result, usage=event.usage)
            yield event


def test_foreign_version_key_from_llm_is_rejected() -> None:
    client, _, headers = make(Rogue(MemoryFileStore()))
    created = client.post("/jobs", data={"text": "Доклад на 2 слайда"}, headers=headers).json()
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert (job["status"], job["error"].split(":")[0]) == ("failed", "invalid_result")
    assert client.get("/presentations", headers=headers).json() == []


def test_llm_unavailable_fails_job_with_code() -> None:
    from app.core.ports import LlmServiceError

    class Down(FakeLlmClient):
        def run_job(self, ctx: RunContext, request: JobRequest) -> Any:
            raise LlmServiceError("llm_unavailable", "ConnectError")

    client, _, headers = make(Down(MemoryFileStore()))
    created = client.post("/jobs", data={"text": "Доклад"}, headers=headers).json()
    job = client.get(f"/jobs/{created['id']}", headers=headers).json()
    assert (job["status"], job["error"].split(":")[0]) == ("failed", "llm_unavailable")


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
    other = login(client, "eve")
    for path in ("previews", "previews/1", "download", "file"):
        assert client.get(f"/versions/{version['id']}/{path}", headers=other).status_code == 404
