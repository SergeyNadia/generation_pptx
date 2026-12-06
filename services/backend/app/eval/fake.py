"""Фейки для прогона оценки без ключей (режим fake): судья и модель Deep Agent.

Судья ставит детерминированные оценки (4 из 5) по критериям рубрики, Deep Agent проходит
инструменты по порядку — так CLI, отчёт и сравнение режимов проверяются в CI.
Качество это не измеряет: метрики в режиме fake — проверка конвейера оценки, а не системы.
"""

import json
import re
import uuid
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pptxgen_contracts.llm_api import ChatResponse, Usage

from app.adapters.memory import FakeModelClient
from app.core.ports import RunContext
from app.eval.judge import RUBRICS

_CRITERIA = re.compile(r"^- ([a-z_]+):", re.MULTILINE)


class EvalFakeModels(FakeModelClient):
    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        if role == "judge":
            text = " ".join(str(m.get("content", "")) for m in messages)
            names = _CRITERIA.findall(text) or list(RUBRICS["generate"])
            verdict = {"criteria": [{"name": n, "score": 4, "reason": "fake"} for n in names]}
            return ChatResponse(content=json.dumps(verdict), model="fake/judge", usage=Usage())
        if ctx.step == "edit:plan":
            plan = {"operations": [{"op": "set_notes", "slide": 1, "notes": "Заметки (fake)"}]}
            return ChatResponse(content=json.dumps(plan), model="fake/editor", usage=Usage())
        return super().chat(ctx, role, messages, **kw)


class _ScriptedAgent(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> "_ScriptedAgent":
        return self


def fake_agent_model(ctx: RunContext) -> Any:
    def call(name: str, **args: Any) -> AIMessage:
        return AIMessage(
            content="", tool_calls=[{"name": name, "args": args, "id": uuid.uuid4().hex}]
        )

    script = [
        call("make_plan"),
        call("write_slides", numbers=[]),
        call("review_presentation"),
        call("save_presentation"),
        AIMessage(content="Готово"),
    ]
    return _ScriptedAgent(messages=iter(script))
