"""Определение языка текста для Quality Gate и метаданных чанка (раздел 5.2).

Без моделей и словарей: доля кириллицы и латиницы среди букв, для латиницы — доля частых
английских служебных слов. Возвращает ru, en, other (другой язык или письменность)
или unknown (букв слишком мало). [Допущение] Украинский и другие кириллические языки
отличаются по буквам і, ї, є, ґ, ў; редкие случаи могут попасть в ru.
"""

import re

_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_OTHER_CYRILLIC = set("іїєґўІЇЄҐЎ")
_EN_FUNCTION_WORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "is",
        "are",
        "was",
        "were",
        "be",
        "by",
        "with",
        "as",
        "at",
        "from",
        "that",
        "this",
        "it",
        "its",
        "has",
        "have",
        "had",
        "not",
        "but",
        "which",
        "will",
        "can",
    ]
)
MIN_LETTERS = 20


def detect_language(text: str) -> str:
    letters = _LETTER.findall(text)
    if len(letters) < MIN_LETTERS:
        return "unknown"
    cyrillic = sum(1 for ch in letters if "Ѐ" <= ch <= "ӿ")
    latin = sum(1 for ch in letters if ch.isascii())
    total = len(letters)
    if cyrillic / total >= 0.5:
        other = sum(1 for ch in letters if ch in _OTHER_CYRILLIC)
        return "other" if other / cyrillic > 0.01 else "ru"
    if latin / total >= 0.5:
        accented = sum(1 for ch in letters if not ch.isascii() and not "\u0400" <= ch <= "\u04ff")
        if accented / total > 0.005:  # ä, ö, ü, ß, é, ñ … — не английский
            return "other"
        words = _WORD.findall(text.lower())
        share = sum(1 for w in words if w in _EN_FUNCTION_WORDS) / len(words)
        return "en" if share >= 0.12 else "other"
    return "other"
