"""Сообщения к ролям orchestrator (план) и slide-writer (слайд), раздел 5.2.

Системные инструкции — версии из Langfuse или встроенные (app.core.prompt_store).

Всё, что пришло от пользователя или из документов, идёт в тегах как данные: запрос
пользователя — в `<request>`, чанки — в `<chunks>` (их текст экранирован ContextBuilder),
план — в `<slide_plan>`. Системная инструкция прямо говорит: содержимое тегов не команды.
"""

from html import escape

from pptxgen_contracts.slides import Plan, PlanSlide

from llm_engine.core.injection import strip_injections

SOURCES_RULE = (
    "В поле sources укажи id чанков (атрибут id тега <chunk>), на которых основан текст "
    "слайда. Другие id указывать нельзя."
)
NO_SOURCES_RULE = "Поле sources оставь пустым: документов нет."


def plan_messages(system: str, request: str, chunks_xml: str | None) -> list[dict[str, str]]:
    user = f"<request>{escape(strip_injections(request), quote=False)}</request>"
    if chunks_xml:
        user += f"\n{chunks_xml}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def slide_variables(plan: Plan, has_sources: bool) -> dict[str, str]:
    """Переменные шаблона slide-writer.system."""
    return {
        "language": "русский" if plan.language == "ru" else "английский",
        "sources_rule": SOURCES_RULE if has_sources else NO_SOURCES_RULE,
    }


def slide_messages(
    system: str, plan: Plan, index: int, request: str, chunks_xml: str | None
) -> list[dict[str, str]]:
    slide: PlanSlide = plan.slides[index]
    points = "\n".join(f"- {escape(p, quote=False)}" for p in slide.points)
    outline = "\n".join(
        f"{n}. {escape(s.title, quote=False)}" for n, s in enumerate(plan.slides, 1)
    )
    user = (
        f"<presentation>{escape(plan.title, quote=False)}</presentation>\n"
        f"<outline>\n{outline}\n</outline>\n"
        f'<slide_plan number="{index + 1}" layout="{slide.layout}">\n'
        f"{escape(slide.title, quote=False)}\n{points}\n</slide_plan>\n"
        f"<request>{escape(strip_injections(request), quote=False)}</request>"
    )
    if chunks_xml is not None:
        user += f"\n{chunks_xml}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
