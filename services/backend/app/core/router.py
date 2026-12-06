"""Роутер на правилах, без LLM (раздел 1).

| Что прислали                     | Исход                                   |
|----------------------------------|-----------------------------------------|
| Ничего                           | «Вы ничего не отправили»                |
| Только файл                      | вопрос «Что сделать с файлом?»          |
| Только текст                     | сценарий 1: генерация с нуля            |
| Текст + pptx                     | сценарий 2: изменение                   |
| Текст + docx, png, jpg           | сценарий 3: генерация по данным         |
| pdf или html, неясно что это     | вопрос пользователю                     |

pdf и html на месте не правятся: из них извлекается содержимое и собирается новый pptx.
Поэтому оба ответа на вопрос ведут в сценарий 3; «rebuild» означает «сохранить структуру
исходной презентации», «source» — «использовать как источник данных».
Сочетания, которых нет в таблице (pptx + документы, несколько pptx), — уточняющий вопрос.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from app.security.gate import FileKind

Scenario = Literal["generate", "edit", "from_docs"]
Choice = Literal["source", "rebuild"]


class Outcome(StrEnum):
    EMPTY = "empty"
    ASK_INTENT = "ask_intent"
    ASK_PDF_HTML = "ask_pdf_html"
    ASK_CLARIFY = "ask_clarify"
    GENERATE = "generate"
    EDIT = "edit"
    FROM_DOCS = "from_docs"
    REBUILD = "rebuild"

    @property
    def asks_user(self) -> bool:
        return self in (
            Outcome.EMPTY,
            Outcome.ASK_INTENT,
            Outcome.ASK_PDF_HTML,
            Outcome.ASK_CLARIFY,
        )


QUESTIONS: dict[Outcome, str] = {
    Outcome.EMPTY: "Вы ничего не отправили",
    Outcome.ASK_INTENT: "Что сделать с файлом?",
    Outcome.ASK_PDF_HTML: (
        "Это готовая презентация, которую нужно пересобрать в pptx, "
        "или документ-источник для новой презентации?"
    ),
    Outcome.ASK_CLARIFY: (
        "Уточните, что сделать: какую презентацию менять и как использовать файлы?"
    ),
}
SCENARIOS: dict[Outcome, Scenario] = {
    Outcome.GENERATE: "generate",
    Outcome.EDIT: "edit",
    Outcome.FROM_DOCS: "from_docs",
    Outcome.REBUILD: "from_docs",
}

DATA_KINDS = {FileKind.DOCX, FileKind.PNG, FileKind.JPG}
AMBIGUOUS_KINDS = {FileKind.PDF, FileKind.HTML}

_SOURCE_INTENT = re.compile(
    r"на основе|по данным|источник|по документ|из документ|по отчёт|по отчет|по материал|"
    r"используя|based on|source|summar",
    re.IGNORECASE,
)
_REBUILD_INTENT = re.compile(
    r"пересобер|пересоз|конвертир|преобразуй|переведи в pptx|в формат pptx|в pptx|"
    r"это презентаци|convert|rebuild|to pptx",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RouteDecision:
    outcome: Outcome
    scenario: Scenario | None
    question: str | None
    reason: str


def _decision(outcome: Outcome, reason: str) -> RouteDecision:
    return RouteDecision(outcome, SCENARIOS.get(outcome), QUESTIONS.get(outcome), reason)


def route(text: str, kinds: Sequence[FileKind], choice: Choice | None = None) -> RouteDecision:
    has_text = bool(text.strip())
    kinds = list(kinds)
    if not has_text and not kinds:
        return _decision(Outcome.EMPTY, "нет ни текста, ни файлов")
    if not has_text:
        return _decision(Outcome.ASK_INTENT, "только файлы, без задания")
    if not kinds:
        return _decision(Outcome.GENERATE, "только текст")

    presentations = kinds.count(FileKind.PPTX)
    others = [kind for kind in kinds if kind is not FileKind.PPTX]
    if presentations == 1 and not others:
        return _decision(Outcome.EDIT, "текст и одна презентация pptx")
    if presentations:
        return _decision(Outcome.ASK_CLARIFY, "pptx вместе с другими файлами или несколько pptx")

    if not AMBIGUOUS_KINDS.intersection(kinds):
        return _decision(Outcome.FROM_DOCS, "текст и документы docx, png, jpg")

    if choice == "source":
        return _decision(Outcome.FROM_DOCS, "пользователь выбрал: документ-источник")
    if choice == "rebuild":
        return _decision(Outcome.REBUILD, "пользователь выбрал: пересобрать презентацию")
    wants_source = bool(_SOURCE_INTENT.search(text))
    wants_rebuild = bool(_REBUILD_INTENT.search(text))
    if wants_source and not wants_rebuild:
        return _decision(Outcome.FROM_DOCS, "pdf/html, из текста ясно: источник данных")
    if wants_rebuild and not wants_source and len(kinds) == 1:
        return _decision(Outcome.REBUILD, "pdf/html, из текста ясно: пересобрать в pptx")
    return _decision(Outcome.ASK_PDF_HTML, "pdf/html: непонятно, презентация это или источник")
