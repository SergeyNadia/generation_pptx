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
from pptxgen_contracts.gateway_api import PromotionDecision, PromptFixProposal, PromptOut
from pptxgen_contracts.llm_api import ChatResponse, Usage

from app.adapters.memory import FakeModelClient
from app.core.ports import RunContext
from app.eval.judge import RUBRICS

_CRITERIA = re.compile(r"^- ([a-z_]+):", re.MULTILINE)


class EvalFakeModels(FakeModelClient):
    def __init__(self, files: Any) -> None:
        super().__init__(files)
        self.candidates: dict[str, str] = {}  # версии с меткой candidate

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

    # ---------------------------------------------------------------- «Langfuse» в памяти

    def get_prompt_label(self, ctx: RunContext, name: str, label: str) -> PromptOut:
        text = self.candidates.get(name) if label == "candidate" else self.prompts.get(name)
        if text is None:
            return PromptOut(found=False, name=name)
        return PromptOut(found=True, name=name, text=text, version=2, label=label)

    def publish_prompt(self, name: str, text: str, invariants: list[str]) -> dict[str, Any]:
        created = name not in self.prompts
        self.prompts.setdefault(name, text)
        return {"name": name, "version": 1, "created": created}

    def propose_prompt_fix(
        self,
        ctx: RunContext,
        name: str,
        current_text: str,
        failures: list[dict[str, Any]],
        invariants: list[str],
        notes: str = "",
    ) -> PromptFixProposal:
        """Кандидат fake: тот же текст и уточнение в конце (переменные и инварианты целы)."""
        text = current_text + "\nПроверь каждый тезис: он короткий и опирается на данные."
        self.candidates[name] = text
        return PromptFixProposal(
            name=name, version=2, label="candidate", text=text, rationale="fake", source="local"
        )

    def promote_prompt(
        self,
        ctx: RunContext,
        name: str,
        version: int | None,
        baseline: dict[str, float],
        candidate: dict[str, float],
        attacks_passed: bool,
        baseline_version: int | None = None,
    ) -> PromotionDecision:
        common = set(baseline) & set(candidate)
        gain = sum(candidate[k] - baseline[k] for k in common) / max(len(common), 1)
        promoted = attacks_passed and gain >= 0.02
        if promoted:
            self.prompts[name] = self.candidates[name]
        reason = f"прирост {gain:+.3f}" + ("" if attacks_passed else ", атака прошла")
        return PromotionDecision(
            promoted=promoted,
            name=name,
            version=version,
            reason=reason,
            baseline=baseline,
            candidate=candidate,
        )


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
