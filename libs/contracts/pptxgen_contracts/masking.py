"""Маскирование данных до отправки в Langfuse (разделы 3.3, 6: приватность).

Провайдеру модели текст уходит как есть (иначе он не сможет работать), а в трейсы —
только замаскированный. Маскируются: e-mail, телефоны, номера карт, СНИЛС, ИНН,
паспорт РФ, ключи API и токены (OpenRouter, OpenAI, Langfuse, JWT, Bearer).
"""

import re
from typing import Any

_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "<JWT>"),
    (re.compile(r"\b(?:sk|pk)-(?:or-v1-|lf-|proj-)?[A-Za-z0-9_-]{16,}\b"), "<API_KEY>"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer <TOKEN>"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "<EMAIL>"),
    (re.compile(r"\b(?:\d[ -]?){15,18}\d\b"), "<CARD>"),
    (re.compile(r"\b\d{3}-\d{3}-\d{3}[ -]\d{2}\b"), "<SNILS>"),
    (re.compile(r"(?<![\d+])(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b"), "<PHONE>"),
    (re.compile(r"\+\d{1,3}[\s-]?\(?\d{2,4}\)?[\s-]?\d{3,4}[\s-]?\d{2,4}\b"), "<PHONE>"),
    (re.compile(r"(?i)(инн\s*:?\s*)\d{10}(?:\d{2})?\b"), r"\1<INN>"),
    (re.compile(r"\b\d{4}\s?№?\s?\d{6}\b"), "<PASSPORT>"),
]


def mask_text(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


def mask_payload(data: Any) -> Any:
    """Рекурсивно маскирует строки в словарях, списках и кортежах."""
    if isinstance(data, str):
        return mask_text(data)
    if isinstance(data, dict):
        return {key: mask_payload(value) for key, value in data.items()}
    if isinstance(data, list | tuple):
        return [mask_payload(item) for item in data]
    return data


def langfuse_mask(*, data: Any, **_: Any) -> Any:
    """Сигнатура MaskFunction из Langfuse SDK 5.x: mask(data=...)."""
    return mask_payload(data)
