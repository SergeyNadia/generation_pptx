"""Этап 3: сквозная цепочка в одном процессе, без сети и Docker.

backend (HttpModelClient) → llm (/v1/*, fake-провайдер, учёт расхода) → mcp (scan_file) →
хранилище файлов backend. Плюс совместимость fake-режима llm со схемами backend.
"""

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import MemoryFileStore, MemoryRepository, eicar_bytes
from app.api.deps import Container
from app.core.ports import BudgetExceededError, RunContext
from app.core.schemas import EditPlan, Plan, SlideSpec, response_json_schema
from app.main import create_app as create_backend
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.fake_schema import Hints, instance
from llm_service.main import create_app as create_llm
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore, UsageEntry
from mcp_service.server import ServiceState, build_server
from pptxgen_contracts.storage_keys import validate_key
from pydantic import SecretStr

TOKEN = "chain-token"


class BackendFilesForMcp:
    """mcp читает те же объекты, что положил backend (как общий бакет SeaweedFS)."""

    def __init__(self, files: MemoryFileStore) -> None:
        self.files = files

    def get(self, key: str, allowed_prefixes: tuple[str, ...]) -> bytes:
        return self.files.get(validate_key(key, allowed_prefixes))

    def put(self, key: str, data: bytes, content_type: str, allowed: tuple[str, ...]) -> None:
        self.files.put(validate_key(key, allowed), data, content_type)


@pytest.fixture
def chain() -> dict[str, Any]:
    files = MemoryFileStore()
    llm_settings = LlmSettings(llm_service_token=SecretStr(TOKEN), llm_provider_mode="fake")
    usage = MemoryUsageStore()
    mcp_state = ServiceState(storage=BackendFilesForMcp(files))
    llm = LlmService(
        llm_settings,
        build_roles(llm_settings),
        FakeProvider(),
        usage,
        MemoryTracer(),
        LocalToolCaller(build_server(mcp_state)),
    )
    llm_client = TestClient(create_llm(llm_settings, run_startup=False, service=llm))
    models = HttpModelClient("http://llm", TOKEN, client=llm_client)
    backend_settings = BackendSettings(env="test", jwt_secret=SecretStr("s" * 40))
    container = Container(backend_settings, MemoryRepository(), files, models, autostart=False)
    backend = TestClient(create_backend(backend_settings, run_startup=False, container=container))
    backend.post("/auth/register", json={"login": "alice", "password": "password123"})
    token = backend.post("/auth/login", json={"login": "alice", "password": "password123"})
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
    return {"backend": backend, "headers": headers, "models": models, "usage": usage}


def upload(chain: dict[str, Any], name: str, data: bytes) -> Any:
    return chain["backend"].post(
        "/jobs",
        data={"text": "Сделай презентацию на основе документа"},
        files=[("files", (name, data, "application/pdf"))],
        headers=chain["headers"],
    )


def test_clean_upload_scanned_through_llm_and_mcp(chain: dict[str, Any]) -> None:
    response = upload(chain, "ok.pdf", b"%PDF-1.7 clean report")
    assert response.status_code == 201, response.text
    assert response.json()["scenario"] == "from_docs"


def test_infected_upload_rejected_through_llm_and_mcp(chain: dict[str, Any]) -> None:
    response = upload(chain, "virus.pdf", b"%PDF-1.7 " + eicar_bytes())
    assert response.status_code == 422
    assert response.json()["details"][0]["code"] == "infected"


def ctx(budget: str = "0.20") -> RunContext:
    return RunContext("alice", uuid.uuid4(), uuid.uuid4(), Decimal(budget), step="plan")


def test_backend_gets_role_answer_and_usage(chain: dict[str, Any]) -> None:
    """Критерий готовности этапа 3: backend получает ответ роли через llm, расход виден."""
    run = ctx()
    models: HttpModelClient = chain["models"]
    answer = models.chat(
        run,
        "orchestrator",
        [{"role": "user", "content": "Презентация про кофе на 6 слайдов"}],
        response_schema=response_json_schema(Plan),
        schema_name="Plan",
    )
    plan = Plan.model_validate_json(answer.content or "")
    assert len(plan.slides) == 6
    summary = models.usage(run)
    assert summary.calls == 1
    assert summary.tokens_in > 0
    assert models.count_tokens("slide-writer", ["Привет"])[0] > 0
    assert models.finish_run(run).calls == 1


def test_budget_exceeded_reaches_backend(chain: dict[str, Any]) -> None:
    run = ctx("0.10")
    chain["usage"].record(
        UsageEntry(str(run.run_id), "alice", "judge", "m", "chat", 0, 0, Decimal("0.10"), "ok", 1)
    )
    with pytest.raises(BudgetExceededError):
        chain["models"].chat(run, "judge", [{"role": "user", "content": "оцени"}])


@pytest.mark.parametrize("model", [Plan, SlideSpec, EditPlan])
def test_fake_mode_output_is_valid_for_backend_schemas(model: Any) -> None:
    data = instance(response_json_schema(model), Hints("Сделай презентацию на 25 слайдов"))
    parsed = model.model_validate(data)
    if model is Plan:
        assert len(parsed.slides) == 20  # просили 25, схема ограничивает 20
    json.dumps(data, ensure_ascii=False)


def test_llm_unavailable_gives_clear_error_and_stores_nothing() -> None:
    import httpx

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("llm down")

    files = MemoryFileStore()
    models = HttpModelClient(
        "http://llm",
        TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(down), base_url="http://llm"),
    )
    settings = BackendSettings(env="test", jwt_secret=SecretStr("s" * 40))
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
    assert (response.status_code, response.json()["code"]) == (503, "llm_unavailable")
    assert files.objects == {}
