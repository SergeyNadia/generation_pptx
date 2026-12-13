"""Фейки для прогона оценки без ключей (режим fake): модель Deep Agent.

Модели и инструменты mcp в режиме fake — llm_engine.fakes.FakeServices (судья ставит 4 из 5),
Langfuse — MemoryHub. Deep Agent проходит инструменты по порядку — так CLI, отчёт и сравнение
режимов проверяются в CI. Качество это не измеряет: метрики в режиме fake — проверка конвейера
оценки, а не системы.
"""

import uuid
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from llm_engine.ports import RunContext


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
