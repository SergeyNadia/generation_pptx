"""Структурированный ответ модели с проверкой и повторами (раздел 3.3).

backend передаёт JSON Schema, проверяет ответ Pydantic-моделью и своими правилами; при ошибке
повторяет вызов с текстом ошибки, не больше `retries` раз (по ТЗ 2). llm повторяет только
сетевые ошибки, 429 и 5xx — смысловую проверку делает backend.
"""

import json
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.ports import ModelClient, RunContext
from app.core.schemas import response_json_schema

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class StructuredOutputError(Exception):
    """Ответ не прошёл проверку после всех повторов (ошибка задачи «невалидный JSON»)."""

    code = "invalid_json"

    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


def extract_json(content: str) -> str:
    text = _FENCE.sub("", content.strip())
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


def describe_error(error: Exception) -> str:
    if isinstance(error, ValidationError):
        parts = []
        for item in error.errors()[:5]:
            where = ".".join(str(p) for p in item["loc"]) or "ответ"
            parts.append(f"{where}: {item['msg']}")
        return "; ".join(parts)
    return str(error)[:500]


def call_structured[M: BaseModel](
    models: ModelClient,
    ctx: RunContext,
    role: str,
    messages: list[dict[str, Any]],
    model: type[M],
    retries: int,
    check: Callable[[M], None] | None = None,
    prompt: dict[str, Any] | None = None,
) -> tuple[M, int]:
    """Возвращает (проверенный объект, число попыток). check бросает ValueError с причиной."""
    schema = response_json_schema(model)
    history = list(messages)
    error_text = ""
    for attempt in range(1, retries + 2):
        extra: dict[str, Any] = {"prompt": prompt} if prompt else {}
        answer = models.chat(
            ctx, role, history, response_schema=schema, schema_name=model.__name__, **extra
        )
        content = answer.content or ""
        try:
            parsed = model.model_validate_json(extract_json(content))
            if check is not None:
                check(parsed)
            return parsed, attempt
        except (ValidationError, ValueError, json.JSONDecodeError) as error:
            error_text = describe_error(error)
            history = [
                *messages,
                {"role": "assistant", "content": content[:4000]},
                {
                    "role": "user",
                    "content": (
                        f"Ответ не прошёл проверку: {error_text}. "
                        f"Исправь и верни только JSON по схеме {model.__name__}."
                    ),
                },
            ]
    raise StructuredOutputError(
        f"{model.__name__}: ответ не прошёл проверку после {retries + 1} попыток ({error_text})",
        retries + 1,
    )
