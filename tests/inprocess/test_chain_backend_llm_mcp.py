"""Сквозная цепочка в одном процессе (замечания преподавателя, п. 1–4), без Docker:

браузер → backend (API) → mcp (uvicorn, JWT backend) → backend /internal/authz/check
(JWT mcp) → llm (JWT mcp, fake-провайдер, учёт расхода) → хранилище файлов backend.
"""

import json
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.mcp_client import McpModelClient
from app.adapters.memory import MemoryFileStore, MemoryRepository, eicar_bytes
from app.api.deps import Container
from app.core.ports import BudgetExceededError, ModelServiceError, RunContext
from app.core.schemas import EditPlan, Plan, SlideSpec, response_json_schema
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.fake_schema import Hints, instance
from llm_service.usage import UsageEntry
from pptxgen_contracts.testing import private_key, signer
from pydantic import SecretStr
from stack import Stack, build_stack


@pytest.fixture
def stack() -> Iterator[Stack]:
    built = build_stack()
    yield built
    built.close()


def upload(stack: Stack, headers: dict[str, str], name: str, data: bytes) -> Any:
    return stack.backend.post(
        "/jobs",
        data={"text": "Сделай презентацию на основе документа"},
        files=[("files", (name, data, "application/pdf"))],
        headers=headers,
    )


def test_clean_upload_scanned_through_mcp(stack: Stack) -> None:
    headers = stack.login()
    response = upload(stack, headers, "ok.pdf", b"%PDF-1.7 clean report")
    assert response.status_code == 201, response.text
    assert response.json()["scenario"] == "from_docs"
    # mcp спросил backend о праве на антивирус (задачи ещё нет — только файлы этой загрузки)
    names = [e.name for e in stack.hub.events]
    assert "tool:scan_file" in names


def test_infected_upload_rejected_through_mcp(stack: Stack) -> None:
    headers = stack.login()
    response = upload(stack, headers, "virus.pdf", b"%PDF-1.7 " + eicar_bytes())
    assert response.status_code == 422
    assert response.json()["details"][0]["code"] == "infected"


def running(stack: Stack, scenario: str = "generate") -> RunContext:
    stack.login()
    return stack.run_context("alice", scenario)


def test_backend_gets_role_answer_and_usage(stack: Stack) -> None:
    """backend получает ответ роли через mcp → llm; расход виден; бюджет — от backend."""
    ctx = running(stack)
    models = stack.models
    answer = models.chat(
        ctx,
        "orchestrator",
        [{"role": "user", "content": "Презентация про кофе на 6 слайдов"}],
        response_schema=response_json_schema(Plan),
        schema_name="Plan",
    )
    plan = Plan.model_validate_json(answer.content or "")
    assert len(plan.slides) == 6
    summary = models.usage(ctx)
    assert summary.calls == 1
    assert summary.tokens_in > 0
    assert models.count_tokens(ctx, "slide-writer", ["Привет"])[0] > 0
    assert models.finish_run(ctx).calls == 1
    [entry] = stack.usage.entries
    assert (entry.owner_id, entry.run_id) == (ctx.owner_id, str(ctx.run_id))


def test_budget_exceeded_reaches_backend(stack: Stack) -> None:
    ctx = running(stack)
    stack.usage.record(
        UsageEntry(
            str(ctx.run_id),
            ctx.owner_id,
            "orchestrator",
            "m",
            "chat",
            0,
            0,
            Decimal("0.20"),
            "ok",
            1,
        )
    )
    with pytest.raises(BudgetExceededError):
        stack.models.chat(ctx, "orchestrator", [{"role": "user", "content": "план"}])


def test_mcp_denies_what_backend_does_not_allow(stack: Stack) -> None:
    """Права решает backend: чужая задача, лишняя роль, судья без права eval — отказ."""
    ctx = running(stack)
    with pytest.raises(ModelServiceError) as denied:
        stack.models.chat(ctx, "judge", [{"role": "user", "content": "оцени"}])
    assert denied.value.code == "forbidden"
    foreign = RunContext("mallory", ctx.run_id, ctx.job_id, ctx.budget_usd, step="x")
    with pytest.raises(ModelServiceError) as other:
        stack.models.chat(foreign, "orchestrator", [{"role": "user", "content": "x"}])
    assert other.value.code == "forbidden"
    with pytest.raises(ModelServiceError) as retrieve:
        stack.models.search_chunks(ctx, "выручка", str(ctx.job_id))  # сценарий 1 без документов
    assert retrieve.value.code == "forbidden"
    assert stack.usage.entries == []  # до llm отказы не дошли


def test_finished_job_loses_access(stack: Stack) -> None:
    ctx = running(stack)
    stack.models.chat(ctx, "orchestrator", [{"role": "user", "content": "план"}])
    stack.container.repo.update_job(ctx.owner_id, ctx.job_id, status="succeeded")
    # ответ backend закэширован в mcp на ttl — новое действие спрашивается заново
    with pytest.raises(ModelServiceError) as denied:
        stack.models.chat(ctx, "slide-writer", [{"role": "user", "content": "слайд"}])
    assert denied.value.code == "forbidden"


def test_backend_token_from_unknown_key_is_rejected(stack: Stack) -> None:
    ctx = running(stack)
    forged = McpModelClient(stack.settings.mcp_url, signer("mcp"))  # не backend и не worker
    with pytest.raises(ModelServiceError) as error:
        forged.chat(ctx, "orchestrator", [{"role": "user", "content": "x"}])
    assert error.value.code == "mcp_error"


@pytest.mark.parametrize("model", [Plan, SlideSpec, EditPlan])
def test_fake_mode_output_is_valid_for_backend_schemas(model: Any) -> None:
    data = instance(response_json_schema(model), Hints("Сделай презентацию на 25 слайдов"))
    parsed = model.model_validate(data)
    if model is Plan:
        assert len(parsed.slides) == 20  # просили 25, схема ограничивает 20
    json.dumps(data, ensure_ascii=False)


def test_mcp_unavailable_gives_clear_error_and_stores_nothing() -> None:
    files = MemoryFileStore()
    models = McpModelClient("http://127.0.0.1:9", signer("backend"), timeout_s=2)
    settings = BackendSettings(
        env="test",
        jwt_secret=SecretStr("s" * 40),
        service_jwt_private_key=SecretStr(private_key("backend")),
    )
    backend = TestClient(
        create_backend(
            settings,
            run_startup=False,
            container=Container(settings, MemoryRepository(), files, models, autostart=False),
        )
    )
    backend.post("/auth/register", json={"login": "bob", "password": "password123"})
    token = backend.post("/auth/login", json={"login": "bob", "password": "password123"})
    response = backend.post(
        "/jobs",
        data={"text": "Сделай"},
        files=[("files", ("a.pdf", b"%PDF-1.7 x", "application/pdf"))],
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
    )
    assert response.status_code == 503
    assert response.json()["code"] in ("mcp_unavailable", "mcp_error")
    assert files.objects == {}


def test_full_generation_through_the_chain(stack: Stack) -> None:
    """Сценарий 1 целиком: задача → очередь (в тесте — сразу) → граф → mcp → llm → .pptx."""
    stack.container.autostart = True
    headers = stack.login()
    created = stack.backend.post(
        "/jobs", data={"text": "Доклад про чай на 3 слайда"}, headers=headers
    )
    assert created.status_code == 201, created.text
    job = stack.backend.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    presentation = stack.backend.get(f"/presentations/{job['presentation_id']}", headers=headers)
    version = presentation.json()["versions"][0]
    file = stack.backend.get(f"/versions/{version['id']}/file", headers=headers)
    assert file.status_code == 200
    assert file.content[:2] == b"PK"
    roles = {e.role for e in stack.usage.entries}
    assert roles == {"orchestrator", "slide-writer"}
    assert {e.owner_id for e in stack.usage.entries} == {job_owner(stack)}


def job_owner(stack: Stack) -> str:
    user = stack.container.repo.get_user_by_login("alice")
    assert user is not None
    return user.owner_id
