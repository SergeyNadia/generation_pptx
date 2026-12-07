"""Этап 7b: Deep Agent над теми же функциями — проверки, лимиты шагов, бюджет.

Модель агента — сценарий из AIMessage с вызовами инструментов (LangChain fake chat model);
шаги генерации — FakeModelClient (валидный JSON по схемам), как в тестах графа.
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.core.agent import AgentEngine, ServiceJwtAuth, gateway_chat_model
from app.core.checks import check_deck
from app.core.context import ContextBuilder
from app.core.generation import GenerationConfig, Generator
from app.core.ingest import DocumentPipeline
from app.core.ports import BudgetExceededError, RunContext
from app.core.runner import JobRunner, RunnerConfig
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts.llm_api import ChatResponse

OWNER = "alice"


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


class Steps(FakeModelClient):
    def __init__(self, files: MemoryFileStore, fail_on_slide: int | None = None) -> None:
        super().__init__(files)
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
        self, script: list[AIMessage], fail_on_slide: int | None = None, limit: int = 100
    ) -> None:
        self.repo, self.files = MemoryRepository(), MemoryFileStore()
        self.models = Steps(self.files, fail_on_slide)
        self.script: Iterator[AIMessage] = iter(script)
        self.remaining = script
        context = ContextBuilder(self.repo, self.models)
        documents = DocumentPipeline(self.repo, self.files, self.models)
        self.generator = Generator(
            self.repo, self.files, self.models, documents, context, GenerationConfig()
        )
        self.agent = AgentEngine(
            self.generator, lambda ctx: ScriptedAgentModel(messages=self.script), limit
        )

    def run(self, text: str, engine: str = "agent") -> Any:
        job = self.repo.create_job(OWNER, text)
        self.repo.update_job(OWNER, job.id, scenario="generate", status="queued", engine=engine)
        runner = JobRunner(
            self.repo, self.models, self.generator, RunnerConfig(), InMemorySaver(), self.agent
        )
        return runner.run(OWNER, job.id)

    def deck_bytes(self, job: Any) -> bytes:
        presentation = self.repo.get_presentation(OWNER, job.presentation_id)
        version = self.repo.get_version(OWNER, presentation.current_version_id)
        return self.files.get(version.file_key)


@pytest.mark.parametrize("engine", ["graph", "agent"])
def test_same_deterministic_checks_for_both_engines(engine: str) -> None:
    env = Env(list(HAPPY))
    job = env.run("Презентация про кофе на 4 слайда", engine)
    assert job.status == "succeeded", job.error
    assert job.engine == engine
    data = env.deck_bytes(job)
    assert check_deck(data, 4) == []
    assert [s.split(":")[0] for s in env.models.chat_steps] == ["plan"] + ["slide"] * 4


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
    job = env.run("Доклад на 2 слайда")
    assert job.status == "succeeded", job.error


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
    job = env.run("Доклад на 3 слайда")
    assert job.status == "succeeded", job.error
    assert env.models.chat_steps.count("slide:2") == 2


def test_agent_that_never_saves_fails_clearly() -> None:
    env = Env([call("make_plan"), AIMessage(content="Я подумаю")])
    job = env.run("x")
    assert (job.status, job.error.split(":")[0]) == ("failed", "agent_incomplete")
    assert env.repo.list_presentations(OWNER) == []


def test_step_limit_stops_looping_agent() -> None:
    env = Env([call("make_plan")] + [call("review_presentation") for _ in range(200)], limit=12)
    job = env.run("x")
    assert (job.status, job.error.split(":")[0]) == ("failed", "recursion_limit")


def test_budget_exceeded_inside_tool_stops_agent() -> None:
    env = Env(list(HAPPY), fail_on_slide=2)
    job = env.run("Доклад на 4 слайда")
    assert (job.status, job.error.split(":")[0]) == ("failed", "budget_exceeded")
    assert env.models.chat_steps[-1] == "slide:2"  # после отказа шаги не продолжаются
    assert env.repo.list_presentations(OWNER) == []


def test_agent_model_goes_through_mcp_gateway_with_fresh_jwt() -> None:
    """Deep Agent ходит в шлюз mcp (замечание п. 2); на каждый запрос — свежий JWT backend."""
    import httpx
    from app.settings import Settings
    from pptxgen_contracts import ServiceTokenVerifier, parse_trusted_keys
    from pptxgen_contracts.testing import private_key, trusted
    from pydantic import SecretStr

    settings = Settings(
        mcp_url="http://mcp-lb:8100",
        service_id="worker",
        service_jwt_private_key=SecretStr(private_key("worker")),
    )
    ctx = RunContext(OWNER, uuid.uuid4(), uuid.uuid4(), Decimal("0.20"), step="agent")
    client = httpx.Client()
    model = gateway_chat_model(settings, http_client=client)(ctx)
    assert model.model_name == "orchestrator"
    assert str(model.openai_api_base) == "http://mcp-lb:8100/v1"
    assert model.use_responses_api is False
    assert model.max_retries == 0
    auth = client.auth
    assert isinstance(auth, ServiceJwtAuth)
    request = httpx.Request("POST", "http://mcp-lb:8100/v1/chat/completions")
    signed = next(auth.auth_flow(request))
    token = signed.headers["Authorization"].split()[1]
    verifier = ServiceTokenVerifier("mcp", parse_trusted_keys(trusted("worker")))
    claims = verifier.verify(token, {"worker"})
    assert claims.subject == OWNER
    assert claims.context["run_id"] == str(ctx.run_id)
    assert claims.context["job_id"] == str(ctx.job_id)
    assert "budget_usd" not in claims.context  # бюджет mcp берёт у backend, не у вызывающего
