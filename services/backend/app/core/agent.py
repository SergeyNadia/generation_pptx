"""Core Engine, режим Deep Agent (этап 7b): агент над теми же функциями, что и граф.

Инструменты агента — обёртки над `Generator`: план, слайды, проверка, сохранение. Проверки
и лимиты те же: Pydantic-схемы и повторы JSON внутри шагов, `sources` ⊆ выданных чанков,
детерминированные проверки файла перед версией, бюджет запуска в llm (агент и его шаги
расходуют один run_id), recursion_limit агента и таймаут задачи.

Модель агента — роль orchestrator через OpenAI-совместимый шлюз mcp `/v1/chat/completions`
(контекст запуска — в JWT, его подписывает backend/worker на каждый запрос); mcp проверяет
права у backend и передаёт бюджет в llm. backend не знает ни провайдера, ни ключей.
Файловые инструменты deepagents работают с виртуальной ФС в состоянии агента (StateBackend),
не с диском backend.

Ошибки: неверный вызов инструмента (рано сохранять, нет плана) возвращается агенту текстом —
он может исправиться; бюджет, невалидный JSON после повторов и сбой llm прерывают задачу.
"""

import time
from collections.abc import Callable
from collections.abc import Generator as GeneratorT
from dataclasses import dataclass, field
from html import escape
from typing import Any

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool, tool

from app.core.checks import check_deck
from app.core.generation import Generator
from app.core.graph import JobTimeoutError
from app.core.ports import RunContext, VersionRecord

ModelFactory = Callable[[RunContext], BaseChatModel]


class AgentIncompleteError(Exception):
    code = "agent_incomplete"


@dataclass
class AgentWork:
    plan: dict[str, Any] | None = None
    slides: dict[int, dict[str, Any]] = field(default_factory=dict)
    version: VersionRecord | None = None
    tool_calls: list[str] = field(default_factory=list)


class AgentEngine:
    def __init__(
        self,
        generator: Generator,
        model_factory: ModelFactory,
        recursion_limit: int = 100,
    ) -> None:
        self.generator = generator
        self.model_factory = model_factory
        self.recursion_limit = recursion_limit

    def run(
        self, ctx: RunContext, request: str, scenario: str, deadline: float
    ) -> tuple[VersionRecord, AgentWork]:
        from deepagents import create_deep_agent

        work = AgentWork()
        if scenario == "from_docs":
            self._guard(deadline)
            self.generator.ingest(ctx, ctx.job_id)
        tools = self._tools(ctx, request, scenario, deadline, work)
        prompt = self.generator.prompts.get(
            ctx, "agent.system", max_slides=self.generator.config.max_slides
        )
        agent = create_deep_agent(
            model=self.model_factory(ctx.at("agent")), tools=tools, system_prompt=prompt.text
        )
        message = f"<request>{escape(request, quote=False)}</request>"
        agent.invoke(
            {"messages": [{"role": "user", "content": message}]},
            {"recursion_limit": self.recursion_limit},
        )
        if work.version is None:
            raise AgentIncompleteError("агент завершил работу, не сохранив презентацию")
        return work.version, work

    @staticmethod
    def _guard(deadline: float) -> None:
        if time.monotonic() > deadline:
            raise JobTimeoutError("превышено время выполнения задачи")

    def _tools(
        self, ctx: RunContext, request: str, scenario: str, deadline: float, work: AgentWork
    ) -> list[BaseTool]:
        generator = self.generator

        def ordered() -> list[dict[str, Any]]:
            return [work.slides[i] for i in sorted(work.slides)]

        @tool
        def make_plan() -> str:
            """Составить план презентации по запросу пользователя. Вызывать первым."""
            self._guard(deadline)
            work.tool_calls.append("make_plan")
            work.plan = generator.plan(ctx, ctx.job_id, request, scenario)
            work.slides.clear()
            titles = "\n".join(f"{n}. {s['title']}" for n, s in enumerate(work.plan["slides"], 1))
            return f"План «{work.plan['title']}», слайдов: {len(work.plan['slides'])}\n{titles}"

        @tool
        def write_slides(numbers: list[int], rewrite: bool = False) -> str:
            """Написать слайды по номерам плана (с 1). Пустой список — все ненаписанные.
            rewrite=true — переписать уже написанные слайды с этими номерами."""
            work.tool_calls.append("write_slides")
            if work.plan is None:
                return "Ошибка: сначала вызови make_plan."
            total = len(work.plan["slides"])
            wanted = numbers or [n for n in range(1, total + 1) if n - 1 not in work.slides]
            bad = [n for n in wanted if not 1 <= n <= total]
            if bad:
                return f"Ошибка: в плане слайды 1–{total}, а запрошены {bad}."
            done = []
            for number in wanted:
                if number - 1 in work.slides and not rewrite:
                    continue
                self._guard(deadline)
                item = generator.slide(ctx, ctx.job_id, work.plan, number - 1, request, scenario)
                work.slides[number - 1] = item
                done.append(f"{number}. {item['spec']['title']}")
            left = total - len(work.slides)
            return f"Готово: {', '.join(done) or 'нечего писать'}. Осталось слайдов: {left}."

        @tool
        def review_presentation() -> str:
            """Собрать презентацию и проверить её детерминированными проверками."""
            work.tool_calls.append("review_presentation")
            if work.plan is None:
                return "Ошибка: сначала вызови make_plan."
            missing = [
                n for n in range(1, len(work.plan["slides"]) + 1) if n - 1 not in work.slides
            ]
            if missing:
                return f"Не написаны слайды: {missing}."
            result = generator.assemble(work.plan, ordered(), ctx.owner_id)
            problems = check_deck(
                result.data, len(work.plan["slides"]), generator.config.max_slides
            )
            notes = problems + result.warnings
            return "Проверка пройдена." if not notes else "Замечания: " + "; ".join(notes)

        @tool
        def save_presentation() -> str:
            """Сохранить презентацию как новую версию. Только после review_presentation."""
            self._guard(deadline)
            work.tool_calls.append("save_presentation")
            if work.version is not None:
                return f"Уже сохранено: версия {work.version.id}."
            if work.plan is None or len(work.slides) != len(work.plan["slides"]):
                return "Ошибка: план и все слайды должны быть готовы."
            work.version = generator.finalize(ctx.at("save"), ctx.job_id, work.plan, ordered())
            return f"Сохранено: версия {work.version.id}."

        return [make_plan, write_slides, review_presentation, save_presentation]


class ServiceJwtAuth(httpx.Auth):
    """httpx-авторизация: свежий JWT backend/worker → mcp на каждый запрос агента.

    Токен живёт 60 с, а агент работает минуты, поэтому статический api_key не подходит."""

    def __init__(self, signer: Any, ctx: RunContext) -> None:
        self.signer = signer
        self.ctx = ctx

    def auth_flow(self, request: httpx.Request) -> GeneratorT[httpx.Request, httpx.Response, None]:
        context = {"run_id": str(self.ctx.run_id), "job_id": str(self.ctx.job_id), "step": "agent"}
        token = self.signer.sign("mcp", self.ctx.owner_id, scope=["tools"], context=context)
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


def gateway_chat_model(settings: Any, http_client: Any = None) -> ModelFactory:
    """Роль orchestrator через OpenAI-совместимый шлюз mcp (/v1/chat/completions).

    Права на вызов mcp проверяет у backend, бюджет запуска передаёт в llm (замечания п. 2–3).
    http_client — свой httpx.Client (в тестах — in-process mcp)."""

    def factory(ctx: RunContext) -> BaseChatModel:
        from langchain_openai import ChatOpenAI
        from pptxgen_contracts import ServiceTokenSigner
        from pydantic import SecretStr

        signer = ServiceTokenSigner(
            settings.service_id, settings.service_jwt_private_key.get_secret_value()
        )
        client = http_client or httpx.Client(timeout=settings.mcp_timeout_s)
        client.auth = ServiceJwtAuth(signer, ctx)
        return ChatOpenAI(
            model="orchestrator",
            base_url=f"{settings.mcp_url.rstrip('/')}/v1",
            api_key=SecretStr("service-jwt"),  # заменяется JWT в ServiceJwtAuth
            use_responses_api=False,
            max_retries=0,  # повторы делает llm (сеть, 429, 5xx) и балансировщик деплойментов
            timeout=settings.mcp_timeout_s,
            http_client=client,
        )

    return factory
