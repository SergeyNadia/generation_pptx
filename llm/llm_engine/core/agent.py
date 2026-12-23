"""Core Engine в llm, режим Deep Agent (этап 7b): агент над теми же функциями, что и граф.

Инструменты агента — обёртки над `Generator`: план, слайды, проверка, сохранение. Проверки
и лимиты те же: Pydantic-схемы и повторы JSON внутри шагов, `sources` ⊆ выданных чанков,
детерминированные проверки файла в mcp build_pptx перед версией, бюджет запуска в llm (агент
и его шаги расходуют один run_id), recursion_limit агента и таймаут задачи.

Модель агента — роль orchestrator через OpenAI-совместимый вход сервиса models
`/v1/chat/completions`. Перед каждым запросом llm проверяет бюджет по базе llm и подписывает
свежий JWT llm → models (в ctx — остаток бюджета), после ответа пишет расход (ModelsCallAuth).
Файловые инструменты deepagents работают с виртуальной ФС в состоянии агента (StateBackend),
не с диском.

Ошибки: неверный вызов инструмента (рано сохранять, нет плана, проверки build_pptx не прошли)
возвращается агенту текстом — он может исправиться; бюджет, невалидный JSON после повторов
и сбой models или mcp прерывают задачу.
"""

import json
import time
import uuid
from collections.abc import Callable
from collections.abc import Generator as GeneratorT
from dataclasses import dataclass, field
from decimal import Decimal
from html import escape
from typing import Any

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.engine_api import JobDocument
from pptxgen_contracts.gateway_api import SCOPE_MODELS
from pptxgen_contracts.models_api import Usage

from llm_engine.core.events import JobEvents
from llm_engine.core.generation import Generator, used_image_keys
from llm_engine.core.graph import JobTimeoutError
from llm_engine.core.injection import strip_injections
from llm_engine.ports import RunContext, ServiceError

ModelFactory = Callable[[RunContext], BaseChatModel]


class AgentIncompleteError(Exception):
    code = "agent_incomplete"


@dataclass
class AgentWork:
    plan: dict[str, Any] | None = None
    slides: dict[int, dict[str, Any]] = field(default_factory=dict)
    version: dict[str, Any] | None = None
    tool_calls: list[str] = field(default_factory=list)


MAX_NUDGES = 8


def next_step_hint(work: AgentWork) -> str:
    """Напоминание агенту, остановившемуся до save_presentation: какой инструмент следующий."""
    if work.plan is None:
        return "Работа не закончена: плана нет. Вызови make_plan."
    total = len(work.plan["slides"])
    missing = [n for n in range(1, total + 1) if n - 1 not in work.slides]
    if missing:
        return (
            f"Работа не закончена: не написаны слайды {missing}. Вызови write_slides с пустым "
            "списком numbers, затем review_presentation и save_presentation."
        )
    return (
        "Работа не закончена: все слайды написаны. Вызови review_presentation и save_presentation."
    )


class AgentEngine:
    def __init__(
        self,
        generator: Generator,
        model_factory: ModelFactory,
        recursion_limit: int = 100,
        nudges: int = 2,
        auto_save: bool = True,
    ) -> None:
        self.generator = generator
        self.model_factory = model_factory
        self.recursion_limit = recursion_limit
        self.nudges = nudges  # напоминаний подряд без продвижения, после — агент сдался
        self.auto_save = auto_save  # всё готово, а save не вызван — сохранить кодом

    def run(
        self,
        ctx: RunContext,
        request: str,
        scenario: str,
        deadline: float,
        target: tuple[uuid.UUID, uuid.UUID],
        documents: list[JobDocument] | None = None,
        events: JobEvents | None = None,
    ) -> tuple[dict[str, Any], AgentWork]:
        from deepagents import create_deep_agent

        events = events or JobEvents()
        work = AgentWork()
        if scenario == "from_docs":
            self._guard(deadline)
            events.stage("ingest")
            self.generator.ingest(ctx, documents or [], events.document)
        events.stage("agent")
        tools = self._tools(ctx, request, scenario, deadline, work, target)
        prompt = self.generator.prompts.get(
            ctx, "agent.system", max_slides=self.generator.config.max_slides
        )
        agent = create_deep_agent(
            model=self.model_factory(ctx.at("agent")), tools=tools, system_prompt=prompt.text
        )
        message = f"<request>{escape(strip_injections(request), quote=False)}</request>"
        config: RunnableConfig = {"recursion_limit": self.recursion_limit}
        state = agent.invoke({"messages": [{"role": "user", "content": message}]}, config)
        # слабые модели после каждого шага спрашивают «Написать слайды?», «Сохранить?» и ждут
        # ответа: напоминаем следующий шаг. Лимит — на напоминания подряд без продвижения,
        # а не на все: агент, который движется по шагам, доводится до конца
        last, idle = -1, 0
        for _ in range(MAX_NUDGES):
            if work.version is not None:
                break
            progress = sum(call != "nudge" for call in work.tool_calls)
            idle = idle + 1 if progress == last else 1
            if idle > self.nudges:
                break
            last = progress
            self._guard(deadline)
            work.tool_calls.append("nudge")
            hint = {"role": "user", "content": next_step_hint(work)}
            state = agent.invoke({"messages": [*state.get("messages", []), hint]}, config)
        plan = work.plan
        if work.version is None and self.auto_save and plan is not None and self._ready(work):
            self._guard(deadline)
            work.tool_calls.append("auto_save")  # видно в ошибке и в оценке agent vs graph
            slides = [work.slides[i] for i in sorted(work.slides)]
            try:
                work.version = self.generator.finalize(ctx.at("save"), plan, slides, *target)
            except ServiceError as error:
                if error.code != "checks_failed":
                    raise
        if work.version is None:
            calls = ", ".join(work.tool_calls) or "нет"
            raise AgentIncompleteError(
                f"агент завершил работу, не сохранив презентацию (вызовы: {calls})"
            )
        return work.version, work

    @staticmethod
    def _ready(work: AgentWork) -> bool:
        return work.plan is not None and len(work.slides) == len(work.plan["slides"])

    @staticmethod
    def _guard(deadline: float) -> None:
        if time.monotonic() >= deadline:  # >=: часы Windows идут шагом ~15 мс
            raise JobTimeoutError("превышено время выполнения задачи")

    def _tools(
        self,
        ctx: RunContext,
        request: str,
        scenario: str,
        deadline: float,
        work: AgentWork,
        target: tuple[uuid.UUID, uuid.UUID],
    ) -> list[BaseTool]:
        generator = self.generator

        def ordered() -> list[dict[str, Any]]:
            return [work.slides[i] for i in sorted(work.slides)]

        @tool
        def make_plan() -> str:
            """Составить план презентации по запросу пользователя. Вызывать первым."""
            self._guard(deadline)
            work.tool_calls.append("make_plan")
            work.plan = generator.plan(ctx, request, scenario)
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
                others = [s for i, s in work.slides.items() if i != number - 1]
                item = generator.slide(
                    ctx, work.plan, number - 1, request, scenario, used_image_keys(others)
                )
                work.slides[number - 1] = item
                done.append(f"{number}. {item['spec']['title']}")
            left = total - len(work.slides)
            return f"Готово: {', '.join(done) or 'нечего писать'}. Осталось слайдов: {left}."

        @tool
        def review_presentation() -> str:
            """Проверить готовность: план есть, все слайды написаны, лимит слайдов соблюдён."""
            work.tool_calls.append("review_presentation")
            if work.plan is None:
                return "Ошибка: сначала вызови make_plan."
            total = len(work.plan["slides"])
            missing = [n for n in range(1, total + 1) if n - 1 not in work.slides]
            if missing:
                return f"Не написаны слайды: {missing}."
            if total > generator.config.max_slides:
                return f"Замечания: слайдов {total}, допустимо {generator.config.max_slides}."
            return "Проверка пройдена."

        @tool
        def save_presentation() -> str:
            """Сохранить презентацию как новую версию. Только после review_presentation."""
            self._guard(deadline)
            work.tool_calls.append("save_presentation")
            if work.version is not None:
                return f"Уже сохранено: версия {work.version['id']}."
            if work.plan is None or len(work.slides) != len(work.plan["slides"]):
                return "Ошибка: план и все слайды должны быть готовы."
            try:
                work.version = generator.finalize(ctx.at("save"), work.plan, ordered(), *target)
            except ServiceError as error:
                if error.code != "checks_failed":
                    raise
                return f"Проверки не пройдены, перепиши слайды: {error.message}"
            return f"Сохранено: версия {work.version['id']}."

        return [make_plan, write_slides, review_presentation, save_presentation]


class ModelsCallAuth(httpx.Auth):
    """httpx-авторизация вызовов Deep Agent в models: бюджет и учёт — в llm.

    Перед запросом: остаток бюджета run_id по базе llm (исчерпан — BudgetExceededError) и свежий
    JWT llm → models (живёт 60 с, а агент работает минуты, поэтому статический ключ не подходит).
    После ответа: usage и cost_usd из ответа models — в usage_log и трейс."""

    requires_response_body = True

    def __init__(
        self, gateway: Any, signer: ServiceTokenSigner, ctx: RunContext, role: str = "orchestrator"
    ) -> None:
        self.gateway = gateway
        self.signer = signer
        self.ctx = ctx
        self.role = role

    def auth_flow(self, request: httpx.Request) -> GeneratorT[httpx.Request, httpx.Response, None]:
        left: Decimal = self.gateway.check_budget(self.ctx, self.role)
        context = {
            "run_id": str(self.ctx.run_id),
            "job_id": str(self.ctx.job_id),
            "budget_usd": str(left),
            "step": self.ctx.step[:120] or "agent",
        }
        token = self.signer.sign("models", self.ctx.owner_id, scope=[SCOPE_MODELS], context=context)
        request.headers["Authorization"] = f"Bearer {token}"
        payload = _request_messages(request)
        response = yield request
        if response.status_code >= 400:
            return
        try:
            body = json.loads(response.content)
            usage = body.get("usage") or {}
            spent = Usage(
                tokens_in=int(usage.get("prompt_tokens", 0)),
                tokens_out=int(usage.get("completion_tokens", 0)),
                cost_usd=Decimal(str(usage.get("cost_usd", "0"))),
            )
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            return
        self.gateway.record_openai(
            self.ctx, self.role, str(body.get("model", "")), spent, payload, _answer(body)
        )


TRACE_MESSAGES = 4  # последние сообщения запроса в трейсе: системный промпт и история — лишнее


def _request_messages(request: httpx.Request) -> Any:
    """Хвост истории агента для трейса (маскирует трейсер)."""
    try:
        messages = json.loads(request.content).get("messages") or []
    except (ValueError, AttributeError, httpx.RequestNotRead):
        return None
    return {"messages_total": len(messages), "last": messages[-TRACE_MESSAGES:]}


def _answer(body: dict[str, Any]) -> Any:
    """Ответ модели: текст и вызовы инструментов — видно, почему агент остановился."""
    choices = body.get("choices") or []
    if not choices:
        return None
    message = choices[0].get("message") or {}
    return {
        "content": message.get("content"),
        "tool_calls": message.get("tool_calls") or [],
        "finish_reason": choices[0].get("finish_reason"),
    }


def models_chat_model(
    gateway: Any,
    signer: ServiceTokenSigner,
    models_url: str,
    timeout_s: float = 180.0,
    http_client: httpx.Client | None = None,
) -> ModelFactory:
    """Роль orchestrator через OpenAI-совместимый вход models (/v1/chat/completions).

    http_client — свой httpx.Client (в тестах — models в процессе)."""

    def factory(ctx: RunContext) -> BaseChatModel:
        from langchain_openai import ChatOpenAI
        from pydantic import SecretStr

        client = http_client or httpx.Client(timeout=timeout_s)
        client.auth = ModelsCallAuth(gateway, signer, ctx)
        return ChatOpenAI(
            model="orchestrator",
            base_url=f"{models_url.rstrip('/')}/v1",
            api_key=SecretStr("service-jwt"),  # заменяется JWT в ModelsCallAuth
            use_responses_api=False,
            max_retries=0,  # повторы делает models (сеть, 429, 5xx) и балансировщик деплойментов
            timeout=timeout_s,
            http_client=client,
        )

    return factory
