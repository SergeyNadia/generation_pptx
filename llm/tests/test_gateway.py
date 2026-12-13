"""Шлюз llm (уровень 2): бюджет по базе llm → JWT llm с остатком → models → учёт и трейс.

models — настоящий сервис в процессе (fake-провайдер или мок провайдера), mcp — заглушка.
Учёт расходов и трейсы Langfuse живут в llm: models только возвращает usage и cost_usd.
"""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from engine_kit import OWNER, AppTransport, ctx
from llm_engine.clients.models import ModelsClient
from llm_engine.gateway import Gateway
from llm_engine.ports import BudgetExceededError, RunContext, ServiceError
from llm_engine.tracing import MemoryTracer
from llm_engine.usage import MemoryUsageStore, UsageEntry
from models_service.main import create_app
from models_service.provider import FakeProvider, HttpProvider
from models_service.roles import build_pools, build_roles
from models_service.service import ModelsService
from models_service.settings import Settings
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.models_api import Usage
from pptxgen_contracts.testing import private_key, trusted
from pydantic import SecretStr


class Mcp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: ServiceError | None = None

    def call(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return {"ok": True, "results": [1, 2]}


class Env:
    def __init__(self, cost: float | None = None, max_budget: str = "5") -> None:
        overrides: dict[str, Any] = {}
        if cost is None:
            provider: Any = FakeProvider()
            overrides["llm_provider_mode"] = "fake"
        else:

            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json={
                    "model": "provider/m",
                    "choices": [{"message": {"role": "assistant", "content": "Привет"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": cost},
                })  # fmt: skip

            provider = HttpProvider(30, 0, httpx.MockTransport(handler))
            overrides.update(
                openrouter_api_key=SecretStr("k"),
                orchestrator_model="a/orch",
                slide_writer_model="a/writer",
                judge_model="a/judge",
            )
        settings = Settings(trusted_service_keys=trusted("llm"), dense_dim=16, colbert_dim=8,
                            **overrides)  # fmt: skip
        service = ModelsService(settings, build_roles(settings), provider,
                                pools=build_pools(settings))  # fmt: skip
        app = create_app(settings, run_startup=False, service=service)

        transport = AppTransport(app)
        signer = ServiceTokenSigner("llm", private_key("llm"))
        self.models = ModelsClient("http://testserver", signer, transport=transport)
        self.mcp = Mcp()
        self.usage = MemoryUsageStore()
        self.tracer = MemoryTracer()
        self.gateway = Gateway(self.models, self.mcp, self.usage, self.tracer,  # type: ignore[arg-type]
                               Decimal(max_budget))  # fmt: skip

    def chat(self, run: RunContext, text: str = "Слайд про рынок") -> Any:
        return self.gateway.chat(run, "slide-writer", [{"role": "user", "content": text}])


def test_chat_records_usage_and_trace_in_llm() -> None:
    env = Env(cost=0.0012)
    run = ctx(step="slide:1")
    answer = env.chat(run)
    assert answer.content == "Привет"
    [entry] = env.usage.entries
    assert (entry.run_id, entry.owner_id, entry.role, entry.status) == (
        str(run.run_id),
        OWNER,
        "slide-writer",
        "ok",
    )
    assert entry.cost_usd == Decimal("0.0012")
    [event] = env.tracer.events
    assert (event.kind, event.name, event.model) == (
        "generation",
        "slide-writer:slide:1",
        "provider/m",
    )
    assert env.gateway.usage(run).calls == 1


@pytest.mark.parametrize(("spent", "allowed"), [("0.19", True), ("0.1999", True), ("0.20", False)])
def test_budget_boundary_checked_before_models(spent: str, allowed: bool) -> None:
    env = Env(cost=0.0)
    run = ctx(budget="0.20")
    env.usage.record(UsageEntry(str(run.run_id), OWNER, "slide-writer", "m", "chat", 0, 0,
                                Decimal(spent), "ok", 1))  # fmt: skip
    if allowed:
        env.chat(run)
    else:
        with pytest.raises(BudgetExceededError):
            env.chat(run)
        assert env.usage.entries[-1].status == "budget_exceeded"
        assert len(env.tracer.events) == 0  # в models не ходили


def test_budget_runs_out_after_calls() -> None:
    env = Env(cost=0.11)
    run = ctx(budget="0.20")
    env.chat(run)  # 0 → 0.11
    env.chat(run)  # 0.11 → 0.22
    with pytest.raises(BudgetExceededError):
        env.chat(run)  # 0.22 ≥ 0.20
    assert [e.status for e in env.usage.entries] == ["ok", "ok", "budget_exceeded"]


def test_budget_is_per_run_and_owner_and_capped() -> None:
    env = Env(cost=0.0, max_budget="0.05")
    run = ctx(budget="50")
    env.usage.record(UsageEntry("other-run", OWNER, "r", "m", "chat", 0, 0, Decimal(1), "ok", 1))
    env.usage.record(
        UsageEntry(str(run.run_id), "bob", "r", "m", "chat", 0, 0, Decimal(1), "ok", 1)
    )
    env.chat(run)
    env.usage.record(UsageEntry(str(run.run_id), OWNER, "r", "m", "chat", 0, 0, Decimal("0.06"),
                                "ok", 1))  # fmt: skip
    with pytest.raises(BudgetExceededError):
        env.chat(run)  # потолок сервиса 0.05, хотя backend просил 50


def test_jwt_carries_budget_left() -> None:
    env = Env(cost=0.0)
    run = ctx(budget="0.20")
    env.usage.record(UsageEntry(str(run.run_id), OWNER, "r", "m", "chat", 0, 0, Decimal("0.05"),
                                "ok", 1))  # fmt: skip
    headers = env.models.headers(run, env.gateway.budget_left(run))
    from pptxgen_contracts import ServiceTokenVerifier, parse_trusted_keys

    claims = ServiceTokenVerifier("models", parse_trusted_keys(trusted("llm"))).verify(
        headers["Authorization"].split()[1], {"llm"}
    )
    assert claims.context["budget_usd"] == "0.15"
    assert claims.subject == OWNER
    assert claims.context["job_id"] == str(run.job_id)


def test_models_error_is_logged_and_raised() -> None:
    env = Env(cost=0.0)
    env.models.http = httpx.Client(
        base_url="http://testserver",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(503, json={"code": "provider_unavailable", "message": "нет"})
        ),
    )
    with pytest.raises(ServiceError) as error:
        env.chat(ctx())
    assert error.value.code == "provider_unavailable"
    assert env.usage.entries[-1].status == "error"
    assert env.tracer.events[-1].error


def test_trace_is_masked() -> None:
    env = Env()
    secret = (
        "Мой email ivan@example.com, тел. +7 (912) 345-67-89, ключ sk-or-v1-abcdef1234567890abcd"
    )
    env.chat(ctx(), secret)
    dumped = json.dumps([e.input for e in env.tracer.events], ensure_ascii=False)
    for raw in ("ivan@example.com", "345-67-89", "sk-or-v1-abcdef"):
        assert raw not in dumped
    assert "<EMAIL>" in dumped


def test_encode_dense_is_budgeted_sparse_is_free() -> None:
    env = Env()
    run = ctx()
    vectors = env.gateway.encode(run, ["выручка", "прибыль"], "document", ["dense", "sparse"])
    assert len(vectors.dense or []) == 2
    assert len(vectors.sparse or []) == 2
    assert [e.endpoint for e in env.usage.entries] == ["embed"]
    env.gateway.encode(run, ["выручка"], "query", ["sparse"])
    assert len(env.usage.entries) == 1  # sparse не стоит денег и не пишется в учёт
    spent = ctx(budget="0")
    with pytest.raises(BudgetExceededError):
        env.gateway.encode(spent, ["а"], "query", ["dense"])
    assert env.gateway.encode(spent, ["а"], "query", ["sparse"]).sparse


def test_tool_calls_are_traced_without_document_text() -> None:
    env = Env()
    run = ctx(step="index")
    env.gateway.call_tool(
        run, "index_chunks", {"points": [{"text": "секрет"}] * 3, "replace_documents": True}
    )
    env.mcp.error = ServiceError("forbidden", "нет доступа")
    with pytest.raises(ServiceError):
        env.gateway.call_tool(run, "build_pptx", {"key": "versions/alice/p/v.pptx"})
    retriever, tool = env.tracer.events
    assert (retriever.kind, retriever.name) == ("retriever", "retriever:index_chunks")
    assert retriever.input == {"points": "<3 шт.>", "replace_documents": True}
    assert (tool.kind, tool.error) == ("tool", "forbidden: нет доступа")


def test_record_openai_from_agent_calls() -> None:
    env = Env()
    run = ctx(step="agent")
    env.gateway.record_openai(
        run, "orchestrator", "m", Usage(tokens_in=5, tokens_out=1, cost_usd=Decimal("0.02"))
    )
    assert env.gateway.budget_left(run) == Decimal("0.18")
    assert env.usage.entries[-1].endpoint == "chat_completions"
