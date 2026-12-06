"""Этап 8, e2e в режиме fake: сценарий 2 через API — новая версия, сверка, откат, оригинал.

Editor-агент — сценарий ответов роли orchestrator; остальное — настоящие backend и python-pptx.
"""

import io
import json
import zipfile
from collections.abc import Callable
from typing import Any

from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.editing import archive_slides
from app.core.ports import RunContext
from app.core.pptx_builder import BuiltSlide, build_presentation, describe
from app.core.schemas import SlideSpec
from app.main import create_app
from app.settings import Settings
from fastapi.testclient import TestClient
from pptxgen_contracts.llm_api import ChatResponse, Usage
from pydantic import SecretStr

Script = Callable[[list[dict[str, Any]], int], str]


def deck(slides: int = 3) -> bytes:
    specs = [SlideSpec(title="Отчёт", layout="title", bullets=[{"text": "2025"}])]
    specs += [
        SlideSpec(title=f"Раздел {i}", bullets=[{"text": f"Выручка выросла на {i}0%"}])
        for i in range(1, slides)
    ]
    return build_presentation("Отчёт", [BuiltSlide(s) for s in specs]).data


class Editor(FakeModelClient):
    def __init__(self, files: MemoryFileStore) -> None:
        super().__init__(files)
        self.script: Script | None = None
        self.attempts = 0

    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        if role == "orchestrator" and ctx.step == "edit:plan" and self.script is not None:
            self.attempts += 1
            return ChatResponse(
                content=self.script(messages, self.attempts), model="s", usage=Usage()
            )
        return super().chat(ctx, role, messages, **kw)


def ops(*operations: dict[str, Any]) -> str:
    return json.dumps({"operations": list(operations)}, ensure_ascii=False)


def make() -> tuple[TestClient, Container, dict[str, str]]:
    settings = Settings(env="test", jwt_secret=SecretStr("s" * 40))
    files = MemoryFileStore()
    container = Container(settings, MemoryRepository(), files, Editor(files))
    client = TestClient(create_app(settings, run_startup=False, container=container))
    client.post("/auth/register", json={"login": "alice", "password": "password123"})
    token = client.post("/auth/login", json={"login": "alice", "password": "password123"})
    return client, container, {"Authorization": f"Bearer {token.json()['access_token']}"}


def slides_xml(data: bytes) -> list[bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return [archive.read(name) for _, name in archive_slides(data)]


def version_bytes(container: Container, owner: str, version_id: str) -> bytes:
    import uuid

    version = container.repo.get_version(owner, uuid.UUID(version_id))
    assert version is not None
    return container.files.get(version.file_key)


def owner_of_client(client: TestClient, headers: dict[str, str]) -> str:
    return str(client.get("/auth/me", headers=headers).json()["owner_id"])


def upload_edit(
    client: TestClient, headers: dict[str, str], text: str, data: bytes
) -> dict[str, Any]:
    created = client.post(
        "/jobs",
        data={"text": text},
        files=[("files", ("Отчёт.pptx", data, "application/octet-stream"))],
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return dict(client.get(f"/jobs/{created.json()['id']}", headers=headers).json())


def test_edit_uploaded_deck_creates_new_version_untouched_slides_bitwise() -> None:
    client, container, headers = make()
    original = deck(4)
    container.models.script = lambda messages, n: ops(  # type: ignore[attr-defined]
        {"op": "replace_text", "slide": 3, "find": "20%", "replace": "25%"}
    )
    job = upload_edit(client, headers, "На третьем слайде замени 20% на 25%", original)
    assert (job["scenario"], job["status"]) == ("edit", "succeeded"), job["error"]
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    versions = presentation["versions"]
    assert [v["version_no"] for v in versions] == [1, 2] or [v["version_no"] for v in versions] == [
        2,
        1,
    ]
    owner = owner_of_client(client, headers)
    by_no = {v["version_no"]: v for v in versions}
    v1 = version_bytes(container, owner, by_no[1]["id"])
    v2 = version_bytes(container, owner, by_no[2]["id"])
    assert v1 == original  # версия 1 — копия загрузки
    assert by_no[2]["parent_version_id"] == by_no[1]["id"]
    before, after = slides_xml(v1), slides_xml(v2)
    assert [b == a for b, a in zip(before, after, strict=True)] == [True, True, False, True]
    assert "Выручка выросла на 25%" in describe(v2)[2]["texts"]
    upload = next(iter(d for d in container.repo.documents.values()))  # type: ignore[attr-defined]
    assert container.files.get(upload.upload_key) == original  # загрузку не трогали


def test_editor_retry_after_bad_index_then_rollback() -> None:
    client, container, headers = make()

    def script(messages: list[dict[str, Any]], attempt: int) -> str:
        if attempt == 1:
            return ops({"op": "delete_slide", "slide": 9})
        assert "слайд 9 из 3" in messages[-1]["content"]  # причина ушла агенту
        return ops(
            {"op": "delete_slide", "slide": 2},
            {"op": "set_notes", "slide": 1, "notes": "Новые заметки"},
        )

    container.models.script = script  # type: ignore[attr-defined]
    job = upload_edit(client, headers, "Удали второй слайд", deck(3))
    assert job["status"] == "succeeded", job["error"]
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    current = presentation["current_version_id"]
    owner = owner_of_client(client, headers)
    edited = describe(version_bytes(container, owner, current))
    assert [s["title"] for s in edited] == ["Отчёт", "Раздел 2"]
    assert edited[0]["notes"] == "Новые заметки"
    first = next(v for v in presentation["versions"] if v["version_no"] == 1)
    rolled = client.post(
        f"/presentations/{job['presentation_id']}/rollback",
        json={"version_id": first["id"]},
        headers=headers,
    ).json()
    assert rolled["current_version_id"] == first["id"]
    assert len(describe(version_bytes(container, owner, first["id"]))) == 3


def test_operations_outside_whitelist_exhaust_retries_no_version() -> None:
    client, container, headers = make()
    container.models.script = lambda messages, n: json.dumps(  # type: ignore[attr-defined]
        {"operations": [{"op": "run_macro", "slide": 1}]}
    )
    job = upload_edit(client, headers, "Запусти макрос", deck(2))
    assert job["status"] == "failed"
    assert job["error"].startswith("invalid_json")
    assert container.models.attempts == 3  # type: ignore[attr-defined]
    presentation = client.get(f"/presentations/{job['presentation_id']}", headers=headers).json()
    assert [v["version_no"] for v in presentation["versions"]] == [1]  # только копия загрузки


def test_edit_existing_presentation_via_endpoint_and_slide_limit() -> None:
    client, container, headers = make()
    container.models.script = lambda messages, n: ops(  # type: ignore[attr-defined]
        {"op": "duplicate_slide", "slide": 2}
    )
    job = upload_edit(client, headers, "Дублируй второй слайд", deck(2))
    pid = job["presentation_id"]
    edited = client.post(f"/presentations/{pid}/edit", json={"text": "ещё раз"}, headers=headers)
    assert edited.status_code == 200
    second = client.get(f"/jobs/{edited.json()['id']}", headers=headers).json()
    assert second["status"] == "succeeded", second["error"]
    presentation = client.get(f"/presentations/{pid}", headers=headers).json()
    assert sorted(v["slide_count"] for v in presentation["versions"]) == [2, 3, 4]

    container.models.script = lambda messages, n: ops(  # type: ignore[attr-defined]
        *[{"op": "duplicate_slide", "slide": 1} for _ in range(20)]
    )
    over = client.post(f"/presentations/{pid}/edit", json={"text": "много"}, headers=headers)
    failed = client.get(f"/jobs/{over.json()['id']}", headers=headers).json()
    assert (failed["status"], failed["error"].split(":")[0]) == ("failed", "checks_failed")


def test_edit_foreign_presentation_is_404() -> None:
    client, container, headers = make()
    container.models.script = lambda messages, n: ops(  # type: ignore[attr-defined]
        {"op": "set_notes", "slide": 1, "notes": "x"}
    )
    job = upload_edit(client, headers, "заметки", deck(2))
    client.post("/auth/register", json={"login": "bob", "password": "password123"})
    token = client.post("/auth/login", json={"login": "bob", "password": "password123"})
    other = {"Authorization": f"Bearer {token.json()['access_token']}"}
    response = client.post(
        f"/presentations/{job['presentation_id']}/edit", json={"text": "x"}, headers=other
    )
    assert response.status_code == 404
