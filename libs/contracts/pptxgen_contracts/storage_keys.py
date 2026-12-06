"""Формат ключей объектов в SeaweedFS (S3). Общий для backend (строит ключи) и mcp (читает
и пишет файлы по ключу, который пришёл от llm): ни один сервис не верит ключу на слово.
"""

import re

PREFIXES = ("uploads", "versions", "previews", "images", "parsed")
MAX_KEY_LENGTH = 512
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class InvalidKeyError(ValueError):
    """Ключ объекта не прошёл проверку (обход пути, чужой префикс, недопустимые символы)."""


def validate_key(key: str, allowed_prefixes: tuple[str, ...] = PREFIXES) -> str:
    if not key or len(key) > MAX_KEY_LENGTH:
        raise InvalidKeyError("пустой или слишком длинный ключ")
    parts = key.split("/")
    if parts[0] not in allowed_prefixes:
        raise InvalidKeyError(f"недопустимый префикс: {parts[0]!r}")
    if len(parts) < 2:
        raise InvalidKeyError("ключ без имени объекта")
    for part in parts[1:]:
        if part in ("", ".", "..") or not _SEGMENT.match(part) or ".." in part:
            raise InvalidKeyError(f"недопустимый сегмент ключа: {part!r}")
    return key
