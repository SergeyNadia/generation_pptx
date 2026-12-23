"""Сценарий 2 в llm: изменение готовой презентации (схема 3.3 B).

1. mcp inspect_pptx: источник — загруженный .pptx (копия становится версией 1 — так к оригиналу
   можно откатиться; сама загрузка не меняется) или текущая версия презентации. Ответ —
   структура слайдов и хэши XML (SHA-256) до правки.
2. Editor-агент (роль orchestrator через models) видит структуру и запрос, возвращает EditPlan.
   Проверка: Pydantic (белый список операций) и пробное применение в mcp (edit_pptx dry_run:
   индексы с учётом изменения числа слайдов, имена фигур, тип диаграммы); ошибка — повтор
   с текстом, не больше json_retries раз.
3. mcp edit_pptx применяет операции к копии: фильтр нового текста, картинки из банка, сверка
   хэшей нетронутых слайдов и числа слайдов, детерминированные проверки. Не сошлось — отказ,
   версия не создаётся.
4. Итог — версии для backend: новая версия с parent_version и списком операций.
"""

import json
import time
import uuid
from dataclasses import dataclass
from html import escape
from typing import Any

from pptxgen_contracts.slides import EditPlan
from pptxgen_contracts.storage_keys import InvalidKeyError, owner_of, validate_key, version_key

from llm_engine.core.graph import JobTimeoutError
from llm_engine.core.injection import strip_injections
from llm_engine.core.prompt_store import PromptStore
from llm_engine.core.structured import call_structured
from llm_engine.ports import RunContext, Services


class NoSourceError(Exception):
    code = "no_source"


@dataclass(frozen=True)
class EditConfig:
    json_retries: int = 2
    max_slides: int = 20


@dataclass(frozen=True)
class EditTarget:
    presentation_id: uuid.UUID
    version_id: uuid.UUID
    source_key: str | None
    source_version_id: uuid.UUID | None = None  # правка загрузки: id версии 1 (копии)
    parent_version_id: uuid.UUID | None = None  # правка сохранённой презентации


class EditService:
    def __init__(
        self,
        services: Services,
        config: EditConfig,
        prompts: PromptStore | None = None,
    ) -> None:
        self.services = services
        self.config = config
        self.prompts = prompts or PromptStore(None)

    def run(
        self, ctx: RunContext, target: EditTarget, request: str, deadline: float
    ) -> list[dict[str, Any]]:
        versions: list[dict[str, Any]] = []
        source, parent, info = self.source(ctx, target, versions)
        self._guard(deadline)
        plan = self.plan(ctx, source, info["structure"], request)
        self._guard(deadline)
        key = version_key(ctx.owner_id, target.presentation_id, target.version_id)
        result = self.services.call_tool(
            ctx.at("edit:apply"),
            "edit_pptx",
            {"source_key": source, "plan": plan.model_dump(mode="json"), "target_key": key},
        )
        versions.append(
            {
                "id": str(target.version_id),
                "file_key": key,
                "parent_version_id": str(parent) if parent else None,
                "operations": list(result.get("operations", [])),
                "slide_count": int(result.get("slide_count", 0)),
                "slide_hashes": [str(h) for h in result.get("slide_hashes", [])],
                "warnings": [str(w) for w in result.get("warnings", [])],
            }
        )
        return versions

    @staticmethod
    def _guard(deadline: float) -> None:
        if time.monotonic() >= deadline:  # >=: часы Windows идут шагом ~15 мс
            raise JobTimeoutError("превышено время выполнения задачи")

    # ---------------------------------------------------------------- источник

    def source(
        self, ctx: RunContext, target: EditTarget, versions: list[dict[str, Any]]
    ) -> tuple[str, uuid.UUID | None, dict[str, Any]]:
        if not target.source_key:
            raise NoSourceError("нет презентации для изменения")
        sections = ("uploads",) if target.source_version_id else ("versions",)
        try:
            validate_key(target.source_key, sections)
            if owner_of(target.source_key) != ctx.owner_id:
                raise InvalidKeyError("чужой ключ")
        except InvalidKeyError as error:
            raise NoSourceError(f"источник правки отклонён: {error}") from error
        if target.source_version_id is None:  # правка сохранённой презентации
            info = self.services.call_tool(
                ctx.at("edit:inspect"), "inspect_pptx", {"source_key": target.source_key}
            )
            return target.source_key, target.parent_version_id, info
        copy = version_key(ctx.owner_id, target.presentation_id, target.source_version_id)
        info = self.services.call_tool(
            ctx.at("edit:inspect"),
            "inspect_pptx",
            {"source_key": target.source_key, "copy_to": copy},
        )
        versions.append(
            {
                "id": str(target.source_version_id),
                "file_key": copy,
                "parent_version_id": None,
                "operations": [],
                "slide_count": int(info.get("slide_count", 0)),
                "slide_hashes": [str(h) for h in info.get("slide_hashes", [])],
                "warnings": [],
            }
        )
        return copy, target.source_version_id, info

    # ---------------------------------------------------------------- план правок

    def plan(
        self, ctx: RunContext, source: str, structure: list[dict[str, Any]], request: str
    ) -> EditPlan:
        deck = json.dumps(structure, ensure_ascii=False)
        system = self.prompts.get(ctx, "editor.system")
        messages = [
            {"role": "system", "content": system.text},
            {
                "role": "user",
                "content": (
                    f"<presentation>{escape(deck, quote=False)}</presentation>\n"
                    f"<request>{escape(strip_injections(request), quote=False)}</request>"
                ),
            },
        ]

        def check(plan: EditPlan) -> None:
            problems = plan.index_problems(len(structure))
            if problems:
                raise ValueError("; ".join(problems))
            verdict = self.services.call_tool(
                ctx.at("edit:check"),
                "edit_pptx",
                {"source_key": source, "plan": plan.model_dump(mode="json"), "dry_run": True},
            )
            if not verdict.get("ok"):
                raise ValueError(str(verdict.get("error") or "операции не применимы"))

        plan, _ = call_structured(
            self.services,
            ctx.at("edit:plan"),
            "orchestrator",
            messages,
            EditPlan,
            self.config.json_retries,
            check,
            system.ref,
        )
        return plan
