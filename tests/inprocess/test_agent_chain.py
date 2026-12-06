"""Этап 7b: Deep Agent через настоящий llm — модель агента и шаги генерации на одном run_id.

backend: модель агента — ChatOpenAI → llm `/v1/chat/completions` (роль orchestrator,
контекст запуска в заголовках); шаги — HttpModelClient → llm `/v1/chat`. llm в режиме real
с провайдером на моке: на запросы с tools отвечает вызовами инструментов по порядку, на
запросы со схемой — валидным JSON. Проверяется, что расход агента и шагов учитывается
вместе и задача останавливается на бюджете.
"""

import json
from decimal import Decimal
from typing import Any

import httpx
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.agent import llm_chat_model
from app.core.checks import check_deck
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.main import create_app as create_llm
from llm_service.provider import HttpProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.server import ServiceState, build_server
from pptxgen_contracts.fake_schema import Hints, instance
from pydantic import SecretStr

TOKEN = "agent-token"
OWNER = "alice"
SEQUENCE = [
    ("make_plan", {}),
    ("write_slides", {"numbers": []}),
    ("review_presentation", {}),
    ("save_presentation", {}),
]


def provider_handler(cost: float) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content)
        usage = {"prompt_tokens": 100, "completion_tokens": 20, "cost": cost}
        if body.get("tools"):
            done = sum(1 for m in body["messages"] if m.get("role") == "tool")
            if done < len(SEQUENCE):
                name, args = SEQUENCE[done]
                message: dict[str, Any] = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{done}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
            else:
                message, finish = {"role": "assistant", "content": "Готово"}, "stop"
        else:
            schema = body["response_format"]["json_schema"]["schema"]
            user = " ".join(str(m.get("content")) for m in body["messages"] if m["role"] == "user")
            message = {
                "role": "assistant",
                "content": json.dumps(instance(schema, Hints(user)), ensure_ascii=False),
            }
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "id": "x",
                "model": body["model"],
                "choices": [{"message": message, "finish_reason": finish}],
                "usage": usage,
            },
        )

    return handle


def run_agent(cost: float, request: str) -> tuple[Any, Container, MemoryUsageStore]:
    llm_settings = LlmSettings(
        llm_service_token=SecretStr(TOKEN),
        llm_provider_mode="real",
        openrouter_api_key=SecretStr("sk-test"),
        orchestrator_model="test/orchestrator",
        slide_writer_model="test/writer",
    )
    usage = MemoryUsageStore()
    service = LlmService(
        llm_settings,
        build_roles(llm_settings),
        HttpProvider(10, 0, httpx.MockTransport(provider_handler(cost))),
        usage,
        MemoryTracer(),
        LocalToolCaller(build_server(ServiceState())),
    )
    with TestClient(create_llm(llm_settings, run_startup=False, service=service)) as llm:
        agent_model = llm_chat_model("http://llm", TOKEN, http_client=llm)  # in-process llm
        files = MemoryFileStore()
        container = Container(
            BackendSettings(env="test", jwt_secret=SecretStr("s" * 40), core_engine="agent"),
            MemoryRepository(),
            files,
            HttpModelClient("http://llm", TOKEN, client=llm),
            agent_model=agent_model,
        )
        job = container.repo.create_job(OWNER, request)
        container.repo.update_job(
            OWNER, job.id, scenario="generate", status="queued", engine="agent"
        )
        done = container.runner().run(OWNER, job.id)
    return done, container, usage


def test_agent_through_llm_produces_checked_deck() -> None:
    done, container, usage = run_agent(0.001, "Презентация про чай на 3 слайда")
    assert done.status == "succeeded", done.error
    presentation = container.repo.get_presentation(OWNER, done.presentation_id)
    version = container.repo.get_version(OWNER, presentation.current_version_id)
    assert check_deck(container.files.get(version.file_key), 3) == []
    roles = [e.role for e in usage.entries if e.run_id == str(done.run_id)]
    assert roles.count("orchestrator") == 5 + 1  # 5 ходов агента + план
    assert roles.count("slide-writer") == 3
    assert done.cost_usd == Decimal("0.009")


def test_agent_stops_on_shared_budget() -> None:
    done, container, usage = run_agent(0.06, "Презентация про чай на 5 слайдов")
    assert (done.status, done.error.split(":")[0]) == ("failed", "budget_exceeded")
    spent = sum(e.cost_usd for e in usage.entries if e.run_id == str(done.run_id))
    assert spent <= Decimal("0.20") + Decimal("0.06")  # последний разрешённый вызов — не больше
    assert usage.entries[-1].status == "budget_exceeded"
    assert container.repo.list_presentations(OWNER) == []
