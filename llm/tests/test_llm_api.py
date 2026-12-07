"""llm-сервис на моке провайдера (httpx.MockTransport), без сети и Postgres.

Вызывает llm только mcp: JWT (iss=mcp, aud=llm, scope llm), контекст запуска — в токене.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_service.main import create_app
from llm_service.provider import FakeProvider, HttpProvider
from llm_service.roles import build_pools, build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore, UsageEntry
from pptxgen_contracts.testing import auth, trusted
from pydantic import SecretStr

RUN = {"run_id": "run-1", "owner_id": "alice", "budget_usd": "0.20", "step": "plan"}


def token_for(run: dict[str, str] | None = None, issuer: str = "mcp") -> dict[str, str]:
    run = run or RUN
    context = {k: v for k, v in run.items() if k != "owner_id"}
    return auth(issuer, "llm", run["owner_id"], ("llm",), **context)


AUTH = token_for()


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

    def chat(self, run: dict[str, str] | None = None, **overrides: Any) -> httpx.Response:
        body = {
            "role": "slide-writer",
            "messages": [{"role": "user", "content": "Слайд про рынок"}],
            **overrides,
        }
        return self.client.post("/v1/chat", json=body, headers=token_for(run))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]


Handler = Callable[[httpx.Request], httpx.Response]


def make(
    responses: list[httpx.Response | Exception] | Handler | None = None,
    mode: str = "real",
    **settings_overrides: Any,
) -> Harness:
    base = {
        "trusted_service_keys": trusted("mcp"),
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
    service = LlmService(
        settings,
        build_roles(settings),
        provider,
        usage,
        tracer,
        pools=build_pools(settings),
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
    headers = token_for({**RUN, "step": "judge"})
    body = {"model": "judge", "messages": [{"role": "user", "content": "оцени"}], "temperature": 0}
    response = h.client.post("/v1/chat/completions", json=body, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["content"] == "Привет"
    assert data["usage"]["prompt_tokens"] == 100
    assert json.loads(h.requests[0].content)["model"] == "anthropic/judge"
    assert h.usage.entries[0].role == "judge"


def test_openai_endpoint_requires_run_context_and_no_stream() -> None:
    h = make()
    body = {"model": "judge", "messages": [{"role": "user", "content": "x"}]}
    no_run = auth("mcp", "llm", "alice", ("llm",))  # токен без ctx.run_id
    assert h.client.post("/v1/chat/completions", json=body, headers=no_run).status_code == 400
    streamed = h.client.post("/v1/chat/completions", json={**body, "stream": True}, headers=AUTH)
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
    summary = h.client.get("/v1/usage", headers=AUTH).json()
    assert (summary["calls"], summary["tokens_in"], summary["cost_usd"]) == (2, 200, "0.0024")
    other = h.client.get("/v1/usage", headers=token_for({**RUN, "owner_id": "bob"})).json()
    assert other["calls"] == 0
    finished = h.client.post("/v1/runs/finish", headers=AUTH).json()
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


# ---------------------------------------------------------------- JWT: llm вызывает только mcp


@pytest.mark.parametrize("issuer", ["backend", "worker"])
def test_only_mcp_may_call_llm(issuer: str) -> None:
    """backend и worker в llm не ходят (замечание п. 2): их токены отклоняются."""
    h = make()
    body = {"role": "slide-writer", "messages": [{"role": "user", "content": "x"}]}
    response = h.client.post("/v1/chat", json=body, headers=token_for(issuer=issuer))
    assert response.status_code == 401
    assert h.requests == []


def test_llm_requires_token_scope_and_audience() -> None:
    h = make()
    body = {"role": "slide-writer", "messages": [{"role": "user", "content": "x"}]}
    assert h.client.post("/v1/chat", json=body).status_code == 401
    wrong_scope = auth("mcp", "llm", "alice", ("tools",), run_id="r", budget_usd="1")
    assert h.client.post("/v1/chat", json=body, headers=wrong_scope).status_code == 401
    wrong_aud = auth("mcp", "backend", "alice", ("llm",), run_id="r", budget_usd="1")
    assert h.client.post("/v1/chat", json=body, headers=wrong_aud).status_code == 401
    assert h.requests == []


def test_run_and_budget_come_from_token_not_body() -> None:
    """Тело не может подменить владельца или бюджет: поля run в ChatRequest нет."""
    h = make([httpx.Response(200, json=completion())])
    body = {
        "role": "slide-writer",
        "messages": [{"role": "user", "content": "x"}],
        "run": {**RUN, "owner_id": "mallory", "budget_usd": "99"},
    }
    assert h.client.post("/v1/chat", json=body, headers=AUTH).status_code == 422
    seed(h, "0.20")
    assert h.chat().status_code == 402  # бюджет 0.20 из токена исчерпан


# ---------------------------------------------------------------- балансировка деплойментов


def test_deployments_share_load_and_fail_over() -> None:
    """Две модели роли: при 429 у первой запрос сразу уходит ко второй (замечание п. 6)."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "a/writer":
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json=completion())

    h = make(handler, slide_writer_model="a/writer,b/writer", llm_max_retries=0)
    first = h.chat()
    assert first.status_code == 200, first.text
    assert first.json()["deployment"] in {"slide-writer#0", "slide-writer#1"}
    seen.clear()
    for _ in range(3):  # a/writer на паузе: все запросы — на b/writer
        assert h.chat().status_code == 200
    assert seen == ["b/writer"] * 3
    statuses = [e.status for e in h.usage.entries]
    assert statuses.count("rate_limited") <= 1


def test_all_deployments_down_gives_503() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    h = make(handler, slide_writer_model="a/w,b/w", llm_max_retries=0)
    response = h.chat()
    assert (response.status_code, response.json()["code"]) == (503, "provider_unavailable")


def test_bad_request_does_not_switch_deployment() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "плохой запрос"}})

    h = make(handler, slide_writer_model="a/w,b/w", llm_max_retries=0)
    assert h.chat().status_code == 502
    assert len(h.requests) == 1


def test_deployment_keys_and_urls_per_model() -> None:
    h = make(
        [httpx.Response(200, json=completion())],
        slide_writer_model="a/w,b/w",
        slide_writer_base_url="https://one.example/v1,https://two.example/v1",
        slide_writer_api_key=SecretStr("k1,k2"),
    )
    pool = h.client.app.state.service.pools["slide-writer"]  # type: ignore[attr-defined]
    roles = [state.role for state in pool.states]
    assert [r.base_url for r in roles] == ["https://one.example/v1", "https://two.example/v1"]
    assert [r.api_key.get_secret_value() for r in roles] == ["k1", "k2"]


def test_mismatched_deployment_lists_are_rejected() -> None:
    from llm_service.roles import RoleConfigError

    with pytest.raises(RoleConfigError):
        build_pools(Settings(slide_writer_model="a,b,c", slide_writer_base_url="x,y"))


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
