"""Завершение задачи в llm (схема 3.5): PNG-превью и проверки новой версии.

mcp render_preview: LibreOffice → PDF → PNG по слайду в `previews/<owner>/<version>/NNN.png`;
ключи из ответа сверяются с ожидаемыми (свой владелец, своя версия). mcp check_pptx: текст
влезает, PNG построены, не пустые и их столько же, сколько слайдов. Сценарий 3 в llm: каждый
содержательный слайд привязан к чанку (slide_sources). Сбой рендера не отменяет готовую
версию: это замечание, а не ошибка задачи (версия сохранена, превью можно построить позже).
"""

import logging
import uuid
from typing import Any

from pptxgen_contracts.storage_keys import preview_key

from llm_engine.ports import BudgetExceededError, RunContext, ServiceError, Services

log = logging.getLogger("pptxgen.llm.finish")


class Finisher:
    def __init__(self, services: Services) -> None:
        self.services = services

    def finish(
        self,
        ctx: RunContext,
        version: dict[str, Any],
        scenario: str,
        sources: list[list[Any]] | None = None,
    ) -> dict[str, Any]:
        """Дописывает в version превью и замечания: preview_count, warnings."""
        warnings = list(version.get("warnings", []))
        if scenario == "from_docs":
            warnings.extend(self._sources(int(version.get("slide_count", 0)), sources or []))
        keys, render_warnings = self._render(ctx, version)
        warnings.extend(render_warnings)
        try:
            checked = self.services.call_tool(
                ctx.at("check"), "check_pptx", {"key": version["file_key"], "previews": keys}
            )
            warnings.extend(str(w) for w in checked.get("warnings", []))
        except (ServiceError, BudgetExceededError) as error:
            log.warning("проверки версии %s не выполнены: %s", version.get("id"), error)
            warnings.append(f"проверки превью не выполнены: {error}")
        return {**version, "preview_count": len(keys), "warnings": list(dict.fromkeys(warnings))}

    @staticmethod
    def _sources(slide_count: int, sources: list[list[Any]]) -> list[str]:
        linked = {int(item[0]) for item in sources}
        missing = [n for n in range(2, slide_count + 1) if n not in linked]  # 1 — титул
        return [f"слайды без привязки к чанкам документов: {missing}"] if missing else []

    def _render(self, ctx: RunContext, version: dict[str, Any]) -> tuple[list[str], list[str]]:
        try:
            answer = self.services.call_tool(
                ctx.at("render"), "render_preview", {"key": version["file_key"]}
            )
        except (ServiceError, BudgetExceededError) as error:
            log.warning("превью версии %s не построено: %s", version.get("id"), error)
            return [], [f"превью не построено: {error}"]
        keys = [str(k) for k in answer.get("keys", [])]
        version_id = uuid.UUID(str(version["id"]))
        expected = [preview_key(ctx.owner_id, version_id, n) for n in range(1, len(keys) + 1)]
        if keys != expected:
            return [], ["превью отклонено: ключи не совпадают с версией"]
        return keys, []
