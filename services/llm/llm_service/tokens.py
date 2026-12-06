"""Подсчёт токенов (/v1/tokens, раздел 3.4).

Токенайзеров моделей OpenRouter локально нет, поэтому для чат-ролей — оценка с запасом 15 %
и пометкой estimated. Кириллица тяжелее латиницы: берём максимум из оценки по символам
и по байтам UTF-8. Фактический расход всё равно берётся из usage ответа провайдера.
[Допущение] Точный токенайзер появится для локальных моделей эмбеддингов (этап 5).
"""

import math
from typing import Any

MARGIN = 1.15
MESSAGE_OVERHEAD = 4
METHOD = "estimate:max(chars/3.5,utf8/4)*1.15"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    base = max(len(text) / 3.5, len(text.encode("utf-8")) / 4.0)
    return math.ceil(base * MARGIN)


def estimate_messages(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        total += estimate_tokens(str(content or "")) + MESSAGE_OVERHEAD
    return total
