"""Завершение задачи (раздел 4.6): PNG-превью и замечания проверок для новой версии.

backend/worker → mcp `render_preview` (права — у backend): LibreOffice → PDF → PNG по слайду в
`previews/<owner>/<version>/NNN.png`. Ключи из ответа сверяются с ожидаемыми (свой
владелец, своя версия), PNG проверяются: их столько же, сколько слайдов, и они не пустые.
Сбой рендера не отменяет готовую версию: это замечание, а не ошибка задачи; бюджет и
недоступность mcp — тоже замечания (версия уже сохранена, превью можно построить позже).
"""

import io
import logging
import uuid

from PIL import Image

from app.core.checks import overflow_warnings
from app.core.keys import preview_key
from app.core.ports import (
    BudgetExceededError,
    FileStore,
    ModelClient,
    ModelServiceError,
    Repository,
    RunContext,
    VersionRecord,
)

log = logging.getLogger("pptxgen.finish")


def is_blank(png: bytes) -> bool:
    """Пустой кадр: все пиксели одного цвета (рендер не нарисовал содержимое)."""
    with Image.open(io.BytesIO(png)) as image:
        extrema = image.convert("L").getextrema()
    return bool(extrema[0] == extrema[1])


class Finisher:
    def __init__(self, repo: Repository, files: FileStore, models: ModelClient) -> None:
        self.repo = repo
        self.files = files
        self.models = models

    def finish(self, ctx: RunContext, presentation_id: uuid.UUID, scenario: str) -> VersionRecord:
        presentation = self.repo.get_presentation(ctx.owner_id, presentation_id)
        if presentation is None or presentation.current_version_id is None:
            raise LookupError(presentation_id)
        version = self.repo.get_version(ctx.owner_id, presentation.current_version_id)
        if version is None:
            raise LookupError(presentation.current_version_id)
        warnings = overflow_warnings(self.files.get(version.file_key))
        if scenario == "from_docs":
            warnings.extend(self._sources(ctx, version))
        previews, render_warnings = self._render(ctx, version)
        warnings.extend(render_warnings)
        return self.repo.set_version_report(ctx.owner_id, version.id, previews, warnings)

    def _sources(self, ctx: RunContext, version: VersionRecord) -> list[str]:
        linked = {s.slide_index for s in self.repo.list_slide_sources(ctx.owner_id, version.id)}
        missing = [n for n in range(2, version.slide_count + 1) if n not in linked]  # 1 — титул
        if not missing:
            return []
        return [f"слайды без привязки к чанкам документов: {missing}"]

    def _render(self, ctx: RunContext, version: VersionRecord) -> tuple[int, list[str]]:
        try:
            answer = self.models.call_tool(
                ctx.at("render"), "render_preview", {"key": version.file_key}
            )
        except (ModelServiceError, BudgetExceededError) as error:
            log.warning("превью версии %s не построено: %s", version.id, error)
            return 0, [f"превью не построено: {error}"]
        keys = [str(k) for k in answer.get("keys", [])]
        expected = [preview_key(ctx.owner_id, version.id, n) for n in range(1, len(keys) + 1)]
        if keys != expected:
            return 0, ["превью отклонено: ключи не совпадают с версией"]
        warnings = []
        if len(keys) != version.slide_count:
            warnings.append(f"превью: {len(keys)} PNG на {version.slide_count} слайдов")
        blank = [n for n, key in enumerate(keys, start=1) if is_blank(self.files.get(key))]
        if blank:
            warnings.append(f"пустые PNG-превью слайдов: {blank}")
        return len(keys), warnings
