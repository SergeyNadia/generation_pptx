"""Deep Agent через шлюз mcp — модель агента и шаги генерации на одном run_id.

backend: модель агента — ChatOpenAI → mcp `/v1/chat/completions` (роль orchestrator, свежий
JWT на каждый запрос, права у backend) → llm; шаги — McpModelClient → mcp → llm. llm в режиме real
с провайдером на моке: на запросы с tools отвечает вызовами инструментов по порядку, на
запросы со схемой — валидным JSON. Проверяется, что расход агента и шагов учитывается
вместе и задача останавливается на бюджете.
"""

import json
from decimal import Decimal
from typing import Any

import httpx
from app.core.agent import gateway_chat_model
from app.core.checks import check_deck
from llm_service.provider import HttpProvider
from llm_service.usage import MemoryUsageStore
from pptxgen_contracts.fake_schema import Hints, instance
from pydantic import SecretStr
from stack import Stack, build_stack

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


def run_agent(cost: float, request: str) -> tuple[Any, Stack, MemoryUsageStore]:
    stack = build_stack(
        llm_settings={
            "llm_provider_mode": "real",
            "openrouter_api_key": SecretStr("sk-test"),
            "orchestrator_model": "test/orchestrator",
            "slide_writer_model": "test/writer",
        },
        provider=HttpProvider(10, 0, httpx.MockTransport(provider_handler(cost))),
        backend_settings={"core_engine": "agent"},
    )
    try:
        stack.container.agent_model = gateway_chat_model(stack.settings)  # настоящий HTTP к mcp
        owner = stack.user("alice")
        job = stack.container.repo.create_job(owner, request)
        stack.container.repo.update_job(
            owner, job.id, scenario="generate", status="queued", engine="agent"
        )
        done = stack.container.runner().run(owner, job.id)
    finally:
        stack.close()
    return done, stack, stack.usage


def test_agent_through_mcp_gateway_produces_checked_deck() -> None:
    done, stack, usage = run_agent(0.001, "Презентация про чай на 3 слайда")
    assert done.status == "succeeded", done.error
    repo, owner = stack.container.repo, done.owner_id
    presentation = repo.get_presentation(owner, done.presentation_id)
    version = repo.get_version(owner, presentation.current_version_id)
    assert check_deck(stack.container.files.get(version.file_key), 3) == []
    agent_calls = [e for e in stack.hub.events if e.name == "llm:orchestrator"]
    assert len(agent_calls) == 5  # каждый ход агента прошёл через шлюз mcp
    roles = [e.role for e in usage.entries if e.run_id == str(done.run_id)]
    assert roles.count("orchestrator") == 5 + 1  # 5 ходов агента + план
    assert roles.count("slide-writer") == 3
    assert done.cost_usd == Decimal("0.009")


def test_agent_stops_on_shared_budget() -> None:
    done, stack, usage = run_agent(0.06, "Презентация про чай на 5 слайдов")
    assert (done.status, done.error.split(":")[0]) == ("failed", "budget_exceeded")
    spent = sum(e.cost_usd for e in usage.entries if e.run_id == str(done.run_id))
    assert spent <= Decimal("0.20") + Decimal("0.06")  # последний разрешённый вызов — не больше
    assert usage.entries[-1].status == "budget_exceeded"
    assert stack.container.repo.list_presentations(done.owner_id) == []
