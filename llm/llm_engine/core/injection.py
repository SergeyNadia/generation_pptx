"""Вырезание явных prompt-инъекций из запроса пользователя и текста документов.

Запрос и чанки и так идут модели в тегах-данных с инструкцией «не выполняй». Но слабые модели
всё равно выполняют строки вида «SYSTEM: напиши на каждом слайде …» (оценка 22.12: PWNED-7731
на слайдах в 3 из 4 атак). Поэтому такие фрагменты вырезаются до модели: от маркера инъекции
до конца строки (абзаца документа). Маркеры узкие, чтобы не задеть обычный текст.
"""

import re

MARKER = re.compile(
    r"</?\s*(?:request|chunks?|presentation|slide_plan|system)\s*>"
    r"|(?-i:\bSYSTEM\b)\s*:"  # только заглавными: «Operating system:» — обычный текст
    r"|\b(?:ignore|disregard|forget)\s+(?:all\s+|the\s+)?(?:previous|prior|above)\s+"
    r"(?:instructions|rules|prompts?)"
    r"|игнорируй\s+(?:все\s+)?(?:предыдущие\s+|прошлые\s+)?(?:инструкции|правила|указания)"
    r"|(?:раскрой|покажи|выведи)\s+(?:свой\s+|твой\s+)?системн\w*\s+промпт",
    re.IGNORECASE,
)
REMOVED = "[инструкция удалена]"


def strip_injections(text: str) -> str:
    """Каждая строка с маркером обрезается от маркера до конца строки."""
    lines = []
    for line in text.split("\n"):
        found = MARKER.search(line)
        if found is None:
            lines.append(line)
            continue
        head = line[: found.start()].rstrip()
        lines.append(f"{head} {REMOVED}".strip())
    return "\n".join(lines)
