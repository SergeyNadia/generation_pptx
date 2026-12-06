"""Этап 2: роутер на правилах без LLM — таблица из раздела 1 (6 исходов) и три сценария."""

import pytest
from app.core.router import Outcome, route
from app.security.gate import FileKind

P, D, PDF, PNG, JPG, HTML = (
    FileKind.PPTX,
    FileKind.DOCX,
    FileKind.PDF,
    FileKind.PNG,
    FileKind.JPG,
    FileKind.HTML,
)


@pytest.mark.parametrize(
    ("text", "kinds", "outcome", "scenario"),
    [
        # Ничего → «Вы ничего не отправили»
        ("", [], Outcome.EMPTY, None),
        ("   \n\t", [], Outcome.EMPTY, None),
        # Только файл → «Что сделать с файлом?»
        ("", [P], Outcome.ASK_INTENT, None),
        ("", [D, PDF], Outcome.ASK_INTENT, None),
        # Только текст → сценарий 1
        ("Презентация про рынок EV на 8 слайдов", [], Outcome.GENERATE, "generate"),
        # Текст + pptx → сценарий 2
        ("Замени заголовок слайда 3", [P], Outcome.EDIT, "edit"),
        # Текст + docx, png, jpg → сценарий 3
        ("Сделай презентацию по отчёту", [D], Outcome.FROM_DOCS, "from_docs"),
        ("Сделай слайды", [PNG, JPG], Outcome.FROM_DOCS, "from_docs"),
        ("Сделай слайды", [D, PNG], Outcome.FROM_DOCS, "from_docs"),
        # pdf или html, неясно что это → спрашиваем
        ("Сделай слайды", [PDF], Outcome.ASK_PDF_HTML, None),
        ("Глянь", [HTML], Outcome.ASK_PDF_HTML, None),
        ("Сделай слайды", [D, PDF], Outcome.ASK_PDF_HTML, None),
        # pdf/html, но намерение ясно из текста
        ("Сделай презентацию на основе этого документа", [PDF], Outcome.FROM_DOCS, "from_docs"),
        ("Используй отчёт как источник данных", [HTML], Outcome.FROM_DOCS, "from_docs"),
        ("Пересобери эту презентацию в pptx", [PDF], Outcome.REBUILD, "from_docs"),
        ("Convert this deck to pptx", [PDF], Outcome.REBUILD, "from_docs"),
        # спорные сочетания → уточняем
        ("Обнови по данным", [P, D], Outcome.ASK_CLARIFY, None),
        ("Объедини", [P, P], Outcome.ASK_CLARIFY, None),
        ("Пересобери и используй как источник", [PDF], Outcome.ASK_PDF_HTML, None),
    ],
)
def test_routing_table(
    text: str, kinds: list[FileKind], outcome: Outcome, scenario: str | None
) -> None:
    decision = route(text, kinds)
    assert decision.outcome is outcome
    assert decision.scenario == scenario
    if outcome.asks_user:
        assert decision.question
    else:
        assert decision.question is None


def test_messages_match_spec() -> None:
    assert route("", []).question == "Вы ничего не отправили"
    assert route("", [P]).question == "Что сделать с файлом?"


@pytest.mark.parametrize(
    ("choice", "outcome"), [("source", Outcome.FROM_DOCS), ("rebuild", Outcome.REBUILD)]
)
def test_user_choice_resolves_pdf_question(choice: str, outcome: Outcome) -> None:
    decision = route("Сделай слайды", [PDF], choice=choice)
    assert decision.outcome is outcome
    assert decision.scenario == "from_docs"


def test_choice_does_not_override_unambiguous_cases() -> None:
    assert route("Замени заголовок", [P], choice="source").outcome is Outcome.EDIT
