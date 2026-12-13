"""Сквозная цепочка в одном процессе (карта уровня 1), без Docker:

браузер → backend (API) → llm (JWT backend, поток событий) → models (JWT llm) и
mcp (uvicorn, JWT llm) → backend /internal/authz/check (JWT mcp) → хранилище файлов backend.
"""

import json
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.llm_client import HttpLlmClient
from app.adapters.memory import MemoryFileStore, MemoryRepository, eicar_bytes
from app.api.deps import Container
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_engine.clients.mcp import McpClient
from llm_engine.ports import BudgetExceededError, RunContext, ServiceError
from llm_engine.usage import UsageEntry
from pptxgen_contracts.fake_schema import Hints, instance
from pptxgen_contracts.slides import EditPlan, Plan, SlideSpec, response_json_schema
from pptxgen_contracts.storage_keys import version_key
from pptxgen_contracts.testing import private_key, signer
from pydantic import SecretStr
from stack import Stack, build_stack

SLIDES = [{"spec": {"title": "Итоги", "layout": "title", "bullets": [{"text": "2025"}]}}]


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


def running(stack: Stack, scenario: str = "generate") -> RunContext:
    stack.login()
    return stack.run_context("alice", scenario)


def build(stack: Stack, ctx: RunContext) -> dict[str, Any]:
    import uuid

    key = version_key(ctx.owner_id, uuid.uuid4(), uuid.uuid4())
    return stack.gateway.call_tool(ctx, "build_pptx", {"key": key, "title": "t", "slides": SLIDES})


def test_clean_upload_scanned_through_llm_and_mcp(stack: Stack) -> None:
    headers = stack.login()
    response = upload(stack, headers, "ok.pdf", b"%PDF-1.7 clean report")
    assert response.status_code == 201, response.text
    assert response.json()["scenario"] == "from_docs"
    # backend → llm /v1/tools/scan_file → mcp scan_file (доступ: файлы этой загрузки)
    assert "tool:scan_file" in [e.name for e in stack.tracer.events]


def test_infected_upload_rejected_through_chain(stack: Stack) -> None:
    headers = stack.login()
    response = upload(stack, headers, "virus.pdf", b"%PDF-1.7 " + eicar_bytes())
    assert response.status_code == 422
    assert response.json()["details"][0]["code"] == "infected"


def test_llm_gets_role_answer_from_models_and_records_usage(stack: Stack) -> None:
    ctx = running(stack)
    answer = stack.gateway.chat(
        ctx,
        "orchestrator",
        [{"role": "user", "content": "Презентация про кофе на 6 слайдов"}],
        response_schema=response_json_schema(Plan),
        schema_name="Plan",
    )
    plan = Plan.model_validate_json(answer.content or "")
    assert len(plan.slides) == 6
    assert stack.gateway.count_tokens(ctx, "slide-writer", ["Привет"])[0] > 0
    [entry] = stack.usage.entries  # учёт — в llm, не в models
    assert (entry.owner_id, entry.run_id, entry.role) == (
        ctx.owner_id,
        str(ctx.run_id),
        "orchestrator",
    )
    assert stack.gateway.finish(ctx).calls == 1


def test_budget_exceeded_before_models(stack: Stack) -> None:
    ctx = running(stack)
    stack.usage.record(UsageEntry(str(ctx.run_id), ctx.owner_id, "orchestrator", "m", "chat",
                                  0, 0, Decimal("0.20"), "ok", 1))  # fmt: skip
    with pytest.raises(BudgetExceededError):
        stack.gateway.chat(ctx, "orchestrator", [{"role": "user", "content": "план"}])


def test_mcp_denies_what_backend_does_not_allow(stack: Stack) -> None:
    """Права решает backend: чужой владелец, действие не по сценарию — отказ mcp."""
    ctx = running(stack)
    assert build(stack, ctx)["slide_count"] == 1
    with pytest.raises(ServiceError) as search:  # сценарий 1: поиск по документам не нужен
        stack.gateway.call_tool(
            ctx, "search_chunks", {"job_id": str(ctx.job_id), "vectors": {"dense": [0.1]}}
        )
    assert search.value.code == "forbidden"
    foreign = RunContext("mallory", ctx.run_id, ctx.job_id, ctx.budget_usd, step="x")
    with pytest.raises(ServiceError) as other:
        build(stack, foreign)
    assert other.value.code == "forbidden"
    with pytest.raises(ServiceError) as prompt:  # check_prompt — только для оценки
        stack.gateway.call_tool(ctx, "check_prompt", {"original": "a", "candidate": "b"})
    assert prompt.value.code == "forbidden"


def test_finished_job_loses_access(stack: Stack) -> None:
    ctx = running(stack)
    build(stack, ctx)
    stack.container.repo.update_job(ctx.owner_id, ctx.job_id, status="succeeded")
    with pytest.raises(ServiceError) as denied:  # новое действие — новый вопрос к backend
        stack.gateway.call_tool(
            ctx, "check_pptx", {"key": version_key(ctx.owner_id, ctx.job_id, ctx.run_id)}
        )
    assert denied.value.code == "forbidden"


@pytest.mark.parametrize("issuer", ["backend", "worker", "mcp"])
def test_only_llm_tokens_reach_mcp(stack: Stack, issuer: str) -> None:
    ctx = running(stack)
    forged = McpClient(stack.mcp.url, signer(issuer), 10)
    with pytest.raises(ServiceError):
        forged.call(ctx, "ping", {})


@pytest.mark.parametrize("model", [Plan, SlideSpec, EditPlan])
def test_fake_mode_output_is_valid_for_engine_schemas(model: Any) -> None:
    data = instance(response_json_schema(model), Hints("Сделай презентацию на 25 слайдов"))
    parsed = model.model_validate(data)
    if model is Plan:
        assert len(parsed.slides) == 20  # просили 25, схема ограничивает 20
    json.dumps(data, ensure_ascii=False)


def test_llm_unavailable_gives_clear_error_and_stores_nothing() -> None:
    files = MemoryFileStore()
    llm = HttpLlmClient("http://127.0.0.1:9", signer("backend"), timeout_s=2)
    settings = BackendSettings(
        env="test",
        jwt_secret=SecretStr("s" * 40),
        service_jwt_private_key=SecretStr(private_key("backend")),
    )
    container = Container(settings, MemoryRepository(), files, llm, autostart=False)
    backend = TestClient(create_backend(settings, run_startup=False, container=container))
    backend.post("/auth/register", json={"login": "bob", "password": "password123"})
    token = backend.post("/auth/login", json={"login": "bob", "password": "password123"})
    response = backend.post(
        "/jobs",
        data={"text": "Сделай"},
        files=[("files", ("a.pdf", b"%PDF-1.7 x", "application/pdf"))],
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "llm_unavailable"
    assert files.objects == {}


def test_full_generation_through_the_chain(stack: Stack) -> None:
    """Сценарий 1 целиком: backend → llm (граф) → models и mcp (build_pptx) → .pptx у backend."""
    stack.container.autostart = True
    headers = stack.login()
    created = stack.backend.post(
        "/jobs", data={"text": "Доклад про чай на 3 слайда"}, headers=headers
    )
    assert created.status_code == 201, created.text
    job = stack.backend.get(f"/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    presentation = stack.backend.get(f"/presentations/{job['presentation_id']}", headers=headers)
    [version] = presentation.json()["versions"]
    assert version["slide_count"] == 3
    file = stack.backend.get(f"/versions/{version['id']}/file", headers=headers)
    assert file.status_code == 200
    assert file.content[:2] == b"PK"  # файл собрал mcp (python-pptx) в общем хранилище
    assert {e.role for e in stack.usage.entries} == {"orchestrator", "slide-writer"}
    owner = stack.container.repo.get_user_by_login("alice")
    assert owner is not None
    assert {e.owner_id for e in stack.usage.entries} == {owner.owner_id}
    kinds = {e.kind for e in stack.tracer.events}
    assert {"generation", "tool"} <= kinds
