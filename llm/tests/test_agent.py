"""Deep Agent в llm над теми же функциями, что и граф: проверки, лимиты шагов, бюджет.

Модель агента — сценарий из AIMessage с вызовами инструментов (LangChain fake chat model);
шаги генерации и инструменты mcp — FakeServices (валидный JSON по схемам), как в тестах графа.
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from engine_kit import OWNER, ctx
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from llm_engine.core.agent import AgentEngine, ModelsCallAuth, models_chat_model
from llm_engine.core.context import ContextBuilder
from llm_engine.core.generation import GenerationConfig, Generator
from llm_engine.core.ingest import DocumentPipeline
from llm_engine.core.runner import JobRunner, RunnerConfig
from llm_engine.fakes import FakeServices
from llm_engine.ports import BudgetExceededError, RunContext
from pptxgen_contracts import ServiceTokenSigner, ServiceTokenVerifier, parse_trusted_keys
from pptxgen_contracts.engine_api import JobEvent, JobRequest
from pptxgen_contracts.models_api import ChatResponse, Usage
from pptxgen_contracts.testing import private_key, trusted


class ScriptedAgentModel(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedAgentModel":
        return self


def call(name: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": uuid.uuid4().hex}])


HAPPY = [
    call("make_plan"),
    call("write_slides", numbers=[]),
    call("review_presentation"),
    call("save_presentation"),
    AIMessage(content="Готово"),
]


class Steps(FakeServices):
    def __init__(self, fail_on_slide: int | None = None) -> None:
        super().__init__()
        self.fail_on_slide = fail_on_slide
        self.chat_steps: list[str] = []

    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        self.chat_steps.append(ctx.step)
        if self.fail_on_slide is not None and ctx.step == f"slide:{self.fail_on_slide}":
            raise BudgetExceededError("бюджет запуска 0.20 USD исчерпан")
        return super().chat(ctx, role, messages, **kw)


class Env:
    def __init__(
        self,
        script: list[AIMessage],
        fail_on_slide: int | None = None,
        limit: int = 100,
        auto_save: bool = True,
    ) -> None:
        self.services = Steps(fail_on_slide)
        self.script: Iterator[AIMessage] = iter(script)
        documents = DocumentPipeline(self.services)
        self.generator = Generator(
            self.services, documents, ContextBuilder(self.services), GenerationConfig()
        )
        self.agent = AgentEngine(
            self.generator,
            lambda ctx: ScriptedAgentModel(messages=self.script),
            limit,
            auto_save=auto_save,
        )

    def run(self, text: str, engine: str = "agent") -> JobEvent:
        job_id = uuid.uuid4()
        request = JobRequest(
            scenario="generate",
            engine=engine,
            request_text=text,
            presentation_id=uuid.uuid5(job_id, "presentation"),
            version_id=uuid.uuid5(job_id, "version"),
        )
        runner = JobRunner(
            self.services, self.generator, RunnerConfig(), InMemorySaver(), self.agent
        )
        return runner.run(ctx(job_id), request, lambda event: None)

    def deck(self, final: JobEvent) -> list[dict[str, Any]]:
        assert final.result is not None, final.error
        return self.services.decks[final.result.versions[-1].file_key]


def code(final: JobEvent) -> str:
    assert final.error is not None, final
    return final.error.code


@pytest.mark.parametrize("engine", ["graph", "agent"])
def test_same_deterministic_checks_for_both_engines(engine: str) -> None:
    env = Env(list(HAPPY))
    final = env.run("Презентация про кофе на 4 слайда", engine)
    assert len(env.deck(final)) == 4  # build_pptx в mcp проверяет колоду одинаково
    [build] = [args for _, name, args in env.services.calls if name == "build_pptx"]
    assert build["expected_slides"] == 4
    assert [s.split(":")[0] for s in env.services.chat_steps] == ["plan"] + ["slide"] * 4


def test_agent_recovers_from_wrong_tool_order() -> None:
    script = [
        call("save_presentation"),  # рано: плана нет — ответ-ошибка, а не падение
        call("write_slides", numbers=[1]),
        call("make_plan"),
        call("write_slides", numbers=[99]),
        call("write_slides", numbers=[]),
        call("save_presentation"),
        AIMessage(content="Готово"),
    ]
    env = Env(script)
    assert len(env.deck(env.run("Доклад на 2 слайда"))) == 2


def test_rewrite_and_review_use_same_slide_function() -> None:
    script = [
        call("make_plan"),
        call("write_slides", numbers=[]),
        call("write_slides", numbers=[2], rewrite=True),
        call("review_presentation"),
        call("save_presentation"),
        AIMessage(content="Готово"),
    ]
    env = Env(script)
    assert len(env.deck(env.run("Доклад на 3 слайда"))) == 3
    assert env.services.chat_steps.count("slide:2") == 2


def test_agent_that_never_saves_fails_clearly() -> None:
    # после двух напоминаний агент всё равно не сохраняет — понятная ошибка с вызовами
    env = Env([call("make_plan"), *[AIMessage(content="Я подумаю")] * 3])
    final = env.run("x")
    assert code(final) == "agent_incomplete"
    assert final.error is not None
    assert "make_plan, nudge, nudge" in final.error.message
    assert env.services.decks == {}


def test_agent_asking_confirmation_each_step_is_led_to_save() -> None:
    # как mistral-small в трейсе: после каждого инструмента — вопрос вместо следующего шага
    script = [
        call("make_plan"),
        AIMessage(content="Написать слайды по плану?"),
        call("write_slides", numbers=[]),
        AIMessage(content="Презентация готова. Сохранить?"),
        call("review_presentation"),
        AIMessage(content="Сохранить презентацию?"),
        call("save_presentation"),
        AIMessage(content="Готово"),
    ]
    env = Env(script, auto_save=False)
    assert len(env.deck(env.run("Доклад на 3 слайда"))) == 3


def test_ready_presentation_is_saved_when_agent_never_calls_save() -> None:
    script = [
        call("make_plan"),
        call("write_slides", numbers=[]),
        *[AIMessage(content="Сохранить?")] * 3,
    ]
    env = Env(script)
    assert len(env.deck(env.run("Доклад на 3 слайда"))) == 3


def test_agent_that_stops_after_plan_is_nudged_to_finish() -> None:
    script = [
        call("make_plan"),
        AIMessage(content="План готов"),  # так останавливается слабая модель
        call("write_slides", numbers=[]),
        call("review_presentation"),
        call("save_presentation"),
        AIMessage(content="Готово"),
    ]
    env = Env(script)
    assert len(env.deck(env.run("Доклад на 3 слайда"))) == 3
    assert env.services.chat_steps.count("plan") == 1  # план не составляется заново


def test_step_limit_stops_looping_agent() -> None:
    env = Env([call("make_plan")] + [call("review_presentation") for _ in range(200)], limit=12)
    assert code(env.run("x")) == "recursion_limit"


def test_budget_exceeded_inside_tool_stops_agent() -> None:
    env = Env(list(HAPPY), fail_on_slide=2)
    assert code(env.run("Доклад на 4 слайда")) == "budget_exceeded"
    assert env.services.chat_steps[-1] == "slide:2"  # после отказа шаги не продолжаются
    assert env.services.decks == {}


class Ledger:
    """Шлюз llm для ModelsCallAuth: остаток бюджета и записанный расход."""

    def __init__(self, left: str = "0.15") -> None:
        self.left = Decimal(left)
        self.recorded: list[tuple[str, str, Usage]] = []

    def check_budget(self, ctx: RunContext, role: str) -> Decimal:
        if self.left <= 0:
            raise BudgetExceededError("бюджет исчерпан")
        return self.left

    def record_openai(
        self,
        ctx: RunContext,
        role: str,
        model: str,
        usage: Usage,
        payload: Any = None,
        output: Any = None,
    ) -> None:
        self.recorded.append((role, model, usage))
        self.traced = (payload, output)


def test_agent_model_goes_to_models_with_fresh_jwt_and_budget_left() -> None:
    """Deep Agent ходит в models напрямую (схема 3.5): на каждый запрос — свежий JWT llm
    с остатком бюджета из базы llm; расход из ответа записывается в llm."""
    run = ctx(step="agent")
    ledger = Ledger("0.15")
    client = httpx.Client()
    signer = ServiceTokenSigner("llm", private_key("llm"))
    model = models_chat_model(ledger, signer, "http://models-lb:8200", http_client=client)(run)
    assert model.model_name == "orchestrator"
    assert str(model.openai_api_base) == "http://models-lb:8200/v1"
    assert model.use_responses_api is False
    assert model.max_retries == 0
    auth = client.auth
    assert isinstance(auth, ModelsCallAuth)
    flow = auth.auth_flow(httpx.Request("POST", "http://models-lb:8200/v1/chat/completions"))
    signed = next(flow)
    token = signed.headers["Authorization"].split()[1]
    verifier = ServiceTokenVerifier("models", parse_trusted_keys(trusted("llm")))
    claims = verifier.verify(token, {"llm"})
    assert claims.subject == OWNER
    assert claims.context["run_id"] == str(run.run_id)
    assert claims.context["job_id"] == str(run.job_id)
    assert claims.context["budget_usd"] == "0.15"
    body = {"model": "m", "usage": {"prompt_tokens": 7, "completion_tokens": 3, "cost_usd": "0.01"}}
    with pytest.raises(StopIteration):
        flow.send(httpx.Response(200, json=body))
    assert ledger.recorded == [
        ("orchestrator", "m", Usage(tokens_in=7, tokens_out=3, cost_usd=Decimal("0.01")))
    ]


def test_agent_call_input_and_answer_go_to_trace() -> None:
    """В трейс — хвост истории агента и его ответ: видно, почему агент остановился."""
    client = httpx.Client()
    ledger = Ledger("0.15")
    signer = ServiceTokenSigner("llm", private_key("llm"))
    models_chat_model(ledger, signer, "http://models", http_client=client)(ctx(step="agent"))
    assert isinstance(client.auth, ModelsCallAuth)
    messages = [{"role": "user", "content": f"m{n}"} for n in range(6)]
    request = httpx.Request(
        "POST", "http://models/v1/chat/completions", json={"messages": messages}
    )
    flow = client.auth.auth_flow(request)
    next(flow)
    answer = {"role": "assistant", "content": "План готов", "tool_calls": []}
    body = {"model": "m", "usage": {}, "choices": [{"message": answer, "finish_reason": "stop"}]}
    with pytest.raises(StopIteration):
        flow.send(httpx.Response(200, json=body))
    payload, output = ledger.traced
    assert payload["messages_total"] == 6
    assert [m["content"] for m in payload["last"]] == ["m2", "m3", "m4", "m5"]
    assert output == {"content": "План готов", "tool_calls": [], "finish_reason": "stop"}


def test_agent_model_stops_before_request_when_budget_spent() -> None:
    client = httpx.Client()
    signer = ServiceTokenSigner("llm", private_key("llm"))
    models_chat_model(Ledger("0"), signer, "http://models", http_client=client)(ctx())
    assert isinstance(client.auth, ModelsCallAuth)
    with pytest.raises(BudgetExceededError):
        next(client.auth.auth_flow(httpx.Request("POST", "http://models/v1/chat/completions")))
