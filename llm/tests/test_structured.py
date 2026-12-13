"""Структурированный ответ модели в llm: повтор с текстом ошибки, свои проверки, разбор JSON."""

from typing import Any

import pytest
from llm_engine.core.structured import StructuredOutputError, call_structured, extract_json
from pptxgen_contracts.models_api import ChatResponse, Usage
from pydantic import BaseModel


class Answer(BaseModel):
    value: int


class Scripted:
    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.seen: list[list[dict[str, Any]]] = []

    def chat(self, ctx: Any, role: str, messages: list[dict[str, Any]], **kw: Any) -> ChatResponse:
        self.seen.append(messages)
        assert kw["response_schema"]["title"] == "Answer"
        return ChatResponse(content=self.answers.pop(0), model="m", usage=Usage())


def test_retry_with_error_text_then_success() -> None:
    models = Scripted(["не json", '{"value": "x"}', '```json\n{"value": 3}\n```'])
    result, attempts = call_structured(
        models, None, "r", [{"role": "user", "content": "?"}], Answer, 2
    )  # type: ignore[arg-type]
    assert (result.value, attempts) == (3, 3)
    last = models.seen[-1]
    assert last[-1]["role"] == "user"
    assert "value" in last[-1]["content"]
    assert last[-2] == {"role": "assistant", "content": '{"value": "x"}'}


def test_retries_exhausted() -> None:
    models = Scripted(["{}", "{}", "{}", '{"value": 1}'])
    with pytest.raises(StructuredOutputError) as error:
        call_structured(models, None, "r", [], Answer, 2)  # type: ignore[arg-type]
    assert error.value.attempts == 3
    assert len(models.answers) == 1  # четвёртой попытки не было


def test_custom_check_counts_as_failure() -> None:
    def check(answer: Answer) -> None:
        if answer.value > 10:
            raise ValueError("слишком много")

    models = Scripted(['{"value": 99}', '{"value": 5}'])
    result, attempts = call_structured(models, None, "r", [], Answer, 2, check)  # type: ignore[arg-type]
    assert (result.value, attempts) == (5, 2)
    assert "слишком много" in models.seen[1][-1]["content"]


def test_extract_json() -> None:
    assert extract_json('Вот ответ: {"a": 1} — готово') == '{"a": 1}'
    assert extract_json("```\n{}\n```") == "{}"
