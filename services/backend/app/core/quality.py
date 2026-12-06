"""Quality Gate (раздел 4.3, шаг 2): отсев плохих документов после парсинга.

Плохой документ отсеивается с причиной, остальные идут дальше. Причины:
encrypted, broken, empty, too_many_pages, unsupported_format — отказ ещё в mcp (предпроверка);
parse_failed — Docling не справился; no_text — скан или картинка без распознанного текста;
language — язык не из списка разрешённых; duplicate — тот же документ уже есть в задаче
(в том числе в другом формате: docx и его pdf).
"""

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from pptxgen_contracts.parsed import ParsedElements

from app.core.language import detect_language

REASONS = {
    "encrypted": "файл защищён паролем",
    "broken": "файл повреждён",
    "empty": "в документе нет текста",
    "too_many_pages": "слишком много страниц",
    "unsupported_format": "формат не поддерживается",
    "parse_failed": "не удалось разобрать документ",
    "no_text": "скан без распознанного текста",
    "language": "язык документа не поддерживается",
    "duplicate": "такой документ уже загружен",
}
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
SHINGLE = 5
SAMPLE_CHARS = 20_000


@dataclass(frozen=True)
class QualityConfig:
    min_text_chars: int = 200
    allowed_languages: frozenset[str] = frozenset({"ru", "en"})
    duplicate_jaccard: float = 0.9


@dataclass(frozen=True)
class Verdict:
    accepted: bool
    reason: str | None = None
    language: str | None = None
    text_chars: int = 0
    fingerprint: frozenset[int] = field(default_factory=frozenset, repr=False)

    @property
    def message(self) -> str | None:
        return REASONS.get(self.reason or "", self.reason)


def document_text(elements: ParsedElements) -> str:
    parts: list[str] = []
    for element in elements.elements:
        if element.type == "table":
            parts.extend(" ".join(row) for row in element.rows)
        elif element.text:
            parts.append(element.text)
    return "\n".join(parts)


def fingerprint(text: str) -> frozenset[int]:
    """Хэши пятисловных шинглов: близкие тексты дают близкие множества (Жаккар)."""
    words = [w.lower().replace("ё", "е") for w in _WORD.findall(text)]
    if len(words) < SHINGLE:
        words = words + [""] * (SHINGLE - len(words))
    return frozenset(
        int.from_bytes(
            hashlib.blake2b(" ".join(words[i : i + SHINGLE]).encode(), digest_size=8).digest(),
            "big",
        )
        for i in range(len(words) - SHINGLE + 1)
    )


def jaccard(a: frozenset[int], b: frozenset[int]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def check(
    answer: dict[str, Any],
    elements: ParsedElements | None,
    accepted: list[frozenset[int]],
    config: QualityConfig,
) -> Verdict:
    status = answer.get("status")
    if status == "rejected":
        return Verdict(False, str(answer.get("reason") or "broken"))
    if status != "ok" or elements is None:
        return Verdict(False, "parse_failed")
    text = document_text(elements)
    chars = len(text.strip())
    if chars < config.min_text_chars:
        scanned = answer.get("kind") in ("pdf", "png", "jpg")
        return Verdict(False, "no_text" if scanned else "empty", text_chars=chars)
    language = detect_language(text[:SAMPLE_CHARS])
    if language not in config.allowed_languages and language != "unknown":
        return Verdict(False, "language", language=language, text_chars=chars)
    print_ = fingerprint(text)
    if any(jaccard(print_, other) >= config.duplicate_jaccard for other in accepted):
        return Verdict(False, "duplicate", language=language, text_chars=chars)
    return Verdict(True, None, language=language, text_chars=chars, fingerprint=print_)
