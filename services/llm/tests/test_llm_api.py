"""Этап 3: llm-сервис на моке провайдера (httpx.MockTransport), без сети и Postgres."""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_service.main import create_app
from llm_service.provider import FakeProvider, HttpProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore, UsageEntry
from mcp_service.server import ServiceState, build_server
from mcp_service.storage import MemoryStorage
from pydantic import SecretStr

TOKEN = "llm-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RUN = {"run_id": "run-1", "owner_id": "alice", "budget_usd": "0.20", "step": "plan"}
EICAR = bytes.fromhex(
    "58354f2150254041505b345c505a58353428505e2937434329377d2445494341522d5354414e444152442d"
    "414e544956495255532d544553542d46494c452124482b482a"
)


def completion(
    content: str = "Привет", cost: float | None = 0.0012, **extra: Any
) -> dict[str, Any]:
    usage: dict[str, Any] = {"prompt_tokens": 100, "completion_tokens": 20}
    if cost is not None:
        usage["cost"] = cost
    return {
        "id": "x",
        "model": "provider/model-v1",
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
        "usage": usage,
        **extra,
    }


@dataclass
class Harness:
    client: TestClient
    usage: MemoryUsageStore
    tracer: MemoryTracer
    requests: list[httpx.Request] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)
    storage: MemoryStorage = field(default_factory=MemoryStorage)

    def chat(self, **overrides: Any) -> httpx.Response:
        body = {
            "role": "slide-writer",
            "messages": [{"role": "user", "content": "Слайд про рынок"}],
            "run": RUN,
            **overrides,
        }
        return self.client.post("/v1/chat", json=body, headers=AUTH)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]


Handler = Callable[[httpx.Request], httpx.Response]


def make(
    responses: list[httpx.Response | Exception] | Handler | None = None,
    mode: str = "real",
    **settings_overrides: Any,
) -> Harness:
    base = {
        "llm_service_token": SecretStr(TOKEN),
        "llm_provider_mode": mode,
        "openrouter_api_key": SecretStr("sk-or-v1-shared"),
        "orchestrator_model": "openai/orch",
        "slide_writer_model": "openai/writer",
        "judge_model": "anthropic/judge",
        "llm_max_retries": 2,
    }
    settings = Settings(**{**base, **settings_overrides})
    usage, tracer = MemoryUsageStore(), MemoryTracer()
    harness = Harness(client=None, usage=usage, tracer=tracer)  # type: ignore[arg-type]
    queue = list(responses) if isinstance(responses, list) else []

    def handler(request: httpx.Request) -> httpx.Response:
        harness.requests.append(request)
        if callable(responses):
            return responses(request)
        item = queue.pop(0) if queue else httpx.Response(200, json=completion())
        if isinstance(item, Exception):
            raise item
        return item

    async def sleep(seconds: float) -> None:
        harness.sleeps.append(seconds)

    provider = (
        FakeProvider()
        if mode == "fake"
        else HttpProvider(30, settings.llm_max_retries, httpx.MockTransport(handler), sleep)
    )
    state = ServiceState(storage=harness.storage)
    service = LlmService(
        settings,
        build_roles(settings),
        provider,
        usage,
        tracer,
        LocalToolCaller(build_server(state)),
    )
    harness.client = TestClient(create_app(settings, run_startup=False, service=service))
    return harness


# ---------------------------------------------------------------- успех и запрос к провайдеру


def test_chat_success_records_usage_and_cost() -> None:
    h = make([httpx.Response(200, json=completion())])
    response = h.chat(response_schema={"type": "object"}, response_schema_name="SlideSpec")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["content"] == "Привет"
    assert body["model"] == "provider/model-v1"
    assert body["usage"] == {"tokens_in": 100, "tokens_out": 20, "cost_usd": "0.0012"}
    [entry] = h.usage.entries
    assert (entry.run_id, entry.owner_id, entry.role, entry.status) == (
        "run-1",
        "alice",
        "slide-writer",
        "ok",
    )
    assert entry.cost_usd == Decimal("0.0012")
    assert entry.model == "provider/model-v1"


def test_request_sent_to_provider() -> None:
    h = make([httpx.Response(200, json=completion())])
    h.chat(response_schema={"type": "object"}, response_schema_name="SlideSpec")
    [request] = h.requests
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-or-v1-shared"  # пустой ключ роли
    body = json.loads(request.content)
    assert body["model"] == "openai/writer"
    assert body["temperature"] == 0.4  # значение роли по умолчанию
    assert body["usage"] == {"include": True}
    assert body["response_format"]["json_schema"]["name"] == "SlideSpec"


def test_role_specific_key_and_base_url_without_code_changes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion())

    h = make(
        handler,
        orchestrator_base_url="http://local-llm:8080/v1/",
        orchestrator_api_key=SecretStr("local-key"),
    )
    h.chat(role="orchestrator")
    [request] = h.requests
    assert str(request.url) == "http://local-llm:8080/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer local-key"
    assert "usage" not in json.loads(request.content)  # не OpenRouter — без usage.include


# ---------------------------------------------------------------- повторы и ошибки


def test_retry_on_429_then_success() -> None:
    h = make(
        [httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(200, json=completion())]
    )
    assert h.chat().status_code == 200
    assert len(h.requests) == 2
    assert h.sleeps == [3.0]
    assert [e.status for e in h.usage.entries] == ["ok"]


def test_persistent_429_gives_rate_limited() -> None:
    h = make([httpx.Response(429)] * 3)
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (429, "rate_limited")
    assert len(h.requests) == 3  # 1 + 2 повтора
    assert [e.status for e in h.usage.entries] == ["rate_limited"]


def test_5xx_retried_4xx_not() -> None:
    h = make([httpx.Response(503), httpx.Response(200, json=completion())])
    assert h.chat().status_code == 200
    assert len(h.requests) == 2
    h = make([httpx.Response(400, json={"error": {"message": "bad request"}})])
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (502, "provider_error")
    assert len(h.requests) == 1


def test_timeout_retried_then_504() -> None:
    h = make([httpx.ReadTimeout("slow")] * 3)
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (504, "provider_timeout")
    assert len(h.requests) == 3
    assert [e.status for e in h.usage.entries] == ["timeout"]


def test_network_error_retried() -> None:
    h = make([httpx.ConnectError("down"), httpx.Response(200, json=completion())])
    assert h.chat().status_code == 200


def test_provider_body_not_json() -> None:
    h = make([httpx.Response(200, content=b"<html>oops</html>")])
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (502, "provider_error")
    assert len(h.requests) == 1


def test_openrouter_error_in_200_body_is_retried() -> None:
    h = make(
        [
            httpx.Response(200, json={"error": {"code": 502, "message": "upstream"}}),
            httpx.Response(200, json=completion()),
        ]
    )
    assert h.chat().status_code == 200
    assert len(h.requests) == 2


def test_invalid_json_content_passed_as_is() -> None:
    h = make([httpx.Response(200, json=completion(content='{"title": oops'))])
    response = h.chat(response_schema={"type": "object"})
    assert response.json()["content"] == '{"title": oops'  # проверяет и повторяет backend


def test_missing_cost_counts_as_zero() -> None:
    h = make([httpx.Response(200, json=completion(cost=None))])
    assert h.chat().json()["usage"]["cost_usd"] == "0"


# ---------------------------------------------------------------- бюджет


def seed(h: Harness, cost: str, run_id: str = "run-1", owner: str = "alice") -> None:
    h.usage.record(
        UsageEntry(run_id, owner, "slide-writer", "m", "chat", 0, 0, Decimal(cost), "ok", 1)
    )


@pytest.mark.parametrize(
    ("spent", "allowed"), [("0.19", True), ("0.1999", True), ("0.20", False), ("0.35", False)]
)
def test_budget_boundary(spent: str, allowed: bool) -> None:
    h = make([httpx.Response(200, json=completion())])
    seed(h, spent)
    response = h.chat()
    if allowed:
        assert response.status_code == 200
    else:
        assert (response.status_code, response.json()["code"]) == (402, "budget_exceeded")
        assert h.requests == []  # к провайдеру не ходили
        assert h.usage.entries[-1].status == "budget_exceeded"


def test_budget_runs_out_after_calls() -> None:
    h = make([httpx.Response(200, json=completion(cost=0.11))] * 3)
    assert h.chat().status_code == 200  # 0 → 0.11
    assert h.chat().status_code == 200  # 0.11 → 0.22
    assert h.chat().status_code == 402  # 0.22 ≥ 0.20
    assert len(h.requests) == 2


def test_budget_is_per_run_and_owner() -> None:
    h = make([httpx.Response(200, json=completion())])
    seed(h, "1.00", run_id="other-run")
    seed(h, "1.00", owner="bob")
    assert h.chat().status_code == 200


def test_budget_capped_by_service_maximum() -> None:
    h = make([httpx.Response(200, json=completion())], max_budget_usd=Decimal("0.05"))
    seed(h, "0.06")
    assert h.chat(run={**RUN, "budget_usd": "50"}).status_code == 402


# ---------------------------------------------------------------- роли


def test_unconfigured_role_in_real_mode() -> None:
    h = make(slide_writer_model="")
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (503, "role_not_configured")


def test_unknown_role_rejected() -> None:
    h = make()
    assert h.chat(role="embeddings").status_code == 422


# ---------------------------------------------------------------- OpenAI-совместимый вход


def test_openai_compatible_endpoint() -> None:
    h = make([httpx.Response(200, json=completion())])
    headers = {
        **AUTH,
        "X-Run-Id": "run-1",
        "X-Owner-Id": "alice",
        "X-Budget-Usd": "0.2",
        "X-Step": "judge",
    }
    body = {"model": "judge", "messages": [{"role": "user", "content": "оцени"}], "temperature": 0}
    response = h.client.post("/v1/chat/completions", json=body, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["content"] == "Привет"
    assert data["usage"]["prompt_tokens"] == 100
    assert json.loads(h.requests[0].content)["model"] == "anthropic/judge"
    assert h.usage.entries[0].role == "judge"


def test_openai_endpoint_requires_run_headers_and_no_stream() -> None:
    h = make()
    body = {"model": "judge", "messages": [{"role": "user", "content": "x"}]}
    assert h.client.post("/v1/chat/completions", json=body, headers=AUTH).status_code == 400
    headers = {**AUTH, "X-Run-Id": "r", "X-Owner-Id": "alice"}
    streamed = h.client.post("/v1/chat/completions", json={**body, "stream": True}, headers=headers)
    assert streamed.status_code == 400


# ---------------------------------------------------------------- токены и учёт


def test_tokens_estimate() -> None:
    h = make()
    response = h.client.post(
        "/v1/tokens",
        json={"role": "slide-writer", "texts": ["Привет, мир", "", "hello"]},
        headers=AUTH,
    )
    data = response.json()
    assert data["estimated"] is True
    assert data["counts"][1] == 0
    assert data["counts"][0] >= len("Привет, мир") / 3.5


def test_usage_summary_and_finish_are_per_owner() -> None:
    h = make([httpx.Response(200, json=completion())] * 2)
    h.chat()
    h.chat()
    summary = h.client.get("/v1/usage?run_id=run-1", headers={**AUTH, "X-Owner-Id": "alice"}).json()
    assert (summary["calls"], summary["tokens_in"], summary["cost_usd"]) == (2, 200, "0.0024")
    other = h.client.get("/v1/usage?run_id=run-1", headers={**AUTH, "X-Owner-Id": "bob"}).json()
    assert other["calls"] == 0
    finished = h.client.post(
        "/v1/runs/run-1/finish", headers={**AUTH, "X-Owner-Id": "alice"}
    ).json()
    assert finished["calls"] == 2


# ---------------------------------------------------------------- трейсы с маскированием


def test_trace_is_masked() -> None:
    h = make([httpx.Response(200, json=completion(content="Пишите на boss@corp.ru"))])
    secret_text = (
        "Мой email ivan@example.com, тел. +7 (912) 345-67-89, ключ sk-or-v1-abcdef1234567890abcd"
    )
    h.chat(messages=[{"role": "user", "content": secret_text}])
    [event] = h.tracer.events
    dumped = json.dumps([event.input, event.output], ensure_ascii=False)
    for raw in ("ivan@example.com", "345-67-89", "sk-or-v1-abcdef", "boss@corp.ru"):
        assert raw not in dumped
    assert "<EMAIL>" in dumped
    assert "<PHONE>" in dumped
    assert "<API_KEY>" in dumped


# ---------------------------------------------------------------- инструменты через mcp


def test_scan_file_tool_through_mcp() -> None:
    h = make()
    h.storage.objects["uploads/alice/j1/a.pdf"] = b"%PDF-1.7 clean"
    h.storage.objects["uploads/alice/j1/b.pdf"] = b"%PDF-1.7 " + EICAR
    body = {"arguments": {"key": "uploads/alice/j1/a.pdf"}, "run": RUN}
    clean = h.client.post("/v1/tools/scan_file", json=body, headers=AUTH).json()
    assert clean["result"]["verdict"] == "clean"
    body["arguments"] = {"key": "uploads/alice/j1/b.pdf"}
    infected = h.client.post("/v1/tools/scan_file", json=body, headers=AUTH).json()
    assert infected["result"]["verdict"] == "infected"
    assert [e.name for e in h.tracer.events] == ["tool:scan_file", "tool:scan_file"]


def test_tool_rejects_foreign_prefix_and_unknown_tool() -> None:
    h = make()
    bad = {"arguments": {"key": "versions/alice/p/v.pptx"}, "run": RUN}
    response = h.client.post("/v1/tools/scan_file", json=bad, headers=AUTH)
    assert (response.status_code, response.json()["code"]) == (502, "tool_error")
    unknown = h.client.post(
        "/v1/tools/index_chunks", json={"arguments": {}, "run": RUN}, headers=AUTH
    )
    assert unknown.status_code == 404


@pytest.mark.parametrize("tool", ["scan_file", "parse_document", "render_preview"])
def test_tool_key_of_other_owner_is_forbidden(tool: str) -> None:
    """Ключ файла с чужим владельцем не доходит до mcp, даже если backend ошибся."""
    h = make()
    h.storage.objects["uploads/bob/j1/a.pdf"] = b"%PDF-1.7 secret"
    arguments = {"key": "uploads/bob/j1/a.pdf", "document_id": str(uuid.uuid4())}
    response = h.client.post(
        f"/v1/tools/{tool}", json={"arguments": arguments, "run": RUN}, headers=AUTH
    )
    assert (response.status_code, response.json()["code"]) == (403, "forbidden_key")
    assert h.tracer.events == []


# ---------------------------------------------------------------- fake-режим и /health


def test_fake_mode_returns_schema_valid_json() -> None:
    h = make(mode="fake")
    schema = {
        "type": "object",
        "required": ["title", "slides"],
        "properties": {
            "title": {"type": "string", "maxLength": 20},
            "slides": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "required": ["title"],
                    "properties": {"title": {"type": "string"}},
                },
            },
        },
    }
    response = h.chat(
        messages=[{"role": "user", "content": "Презентация про кофе на 4 слайда"}],
        response_schema=schema,
    )
    data = json.loads(response.json()["content"])
    assert len(data["slides"]) == 4
    assert len(data["title"]) <= 20
    assert h.usage.entries[0].model == "fake/slide-writer"


def test_health_reports_roles_in_fake_mode() -> None:
    h = make(mode="fake")
    with h.client:
        body = h.client.get("/health").json()
    assert body["status"] == "ok"
    assert body["checks"]["role:orchestrator"] == "fake"


def test_health_checks_role_capabilities() -> None:
    catalog = {
        "data": [
            {
                "id": "openai/orch",
                "context_length": 128000,
                "supported_parameters": ["tools", "response_format"],
            },
            {
                "id": "openai/writer",
                "context_length": 8000,
                "supported_parameters": ["response_format"],
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=catalog)

    h = make(handler)
    with h.client:
        body = h.client.get("/health").json()
    assert body["status"] == "degraded"
    assert body["checks"]["role:orchestrator"] == "ok"
    assert body["checks"]["role:slide-writer"].startswith("fail: контекст 8000")
    assert body["checks"]["role:judge"] == "fail: модель не найдена у провайдера"
    assert body["checks"]["role:embeddings"] == "not_configured"


def test_owner_id_for_tools_comes_from_run_context() -> None:
    """find_image, index_chunks, search_chunks получают owner_id из RunInfo, а не от модели."""
    calls: list[tuple[str, dict[str, Any]]] = []

    class Recorder:
        async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            calls.append((name, arguments))
            return {"key": "images/alice/x.png"}

    h = make()
    h.client.app.state.service.tools = Recorder()  # type: ignore[attr-defined]
    body = {"arguments": {"query": "кофе", "owner_id": "mallory"}, "run": RUN}
    assert h.client.post("/v1/tools/find_image", json=body, headers=AUTH).status_code == 200
    assert calls == [("find_image", {"query": "кофе", "owner_id": "alice"})]
