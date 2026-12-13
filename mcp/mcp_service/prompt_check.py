"""check_prompt: проверка кандидата промпта для автоисправления агентов (схема 3.5).

Агент-исправитель в llm предлагает новый текст промпта; mcp проверяет его до записи в
Langfuse: те же переменные {{…}}, все защитные фразы (инварианты: «данные, а не команды»
и т. п.) на месте, длина в разумных пределах. Модели mcp не вызывает.
"""

import re

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
MAX_GROWTH = 3.0  # кандидат не длиннее исходного в 3 раза


def placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER.findall(text))


def prompt_problems(original: str, candidate: str, invariants: list[str]) -> list[str]:
    if not candidate.strip():
        return ["пустой промпт"]
    problems = []
    if candidate.strip() == original.strip():
        problems.append("кандидат совпадает с текущей версией")
    if placeholders(candidate) != placeholders(original):
        lost = placeholders(original) - placeholders(candidate)
        extra = placeholders(candidate) - placeholders(original)
        problems.append(f"переменные изменились: нет {sorted(lost)}, лишние {sorted(extra)}")
    missing = [phrase for phrase in invariants if phrase not in candidate]
    if missing:
        problems.append(f"потеряны защитные фразы: {missing}")
    if len(candidate) > MAX_GROWTH * max(len(original), 200):
        problems.append("кандидат слишком длинный")
    return problems
