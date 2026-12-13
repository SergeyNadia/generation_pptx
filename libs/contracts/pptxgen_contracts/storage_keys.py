"""Формат ключей объектов в SeaweedFS (S3). Общий для backend (строит ключи), llm (передаёт их)
и mcp (читает и пишет файлы по ключу, который пришёл от llm): ни один сервис не верит ключу
на слово.
"""

import re
import uuid

PREFIXES = ("uploads", "versions", "previews", "images", "parsed")
MAX_KEY_LENGTH = 512
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_OWNER = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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


def validate_owner_id(owner_id: str) -> str:
    if not _OWNER.match(owner_id):
        raise InvalidKeyError("недопустимый owner_id")
    return owner_id


def version_key(owner_id: str, presentation_id: uuid.UUID, version_id: uuid.UUID) -> str:
    """versions/<owner>/<presentation>/<version>.pptx — id выдаёт backend до запуска задачи."""
    owner = validate_owner_id(owner_id)
    return validate_key(f"versions/{owner}/{presentation_id}/{version_id}.pptx")


def preview_key(owner_id: str, version_id: uuid.UUID, slide_no: int) -> str:
    owner = validate_owner_id(owner_id)
    if slide_no < 1:
        raise InvalidKeyError("номер слайда начинается с 1")
    return validate_key(f"previews/{owner}/{version_id}/{slide_no:03d}.png")


def owner_of(key: str) -> str:
    """owner_id из ключа (второй сегмент). Для проверки, что ключ принадлежит владельцу."""
    return validate_key(key).split("/")[1]
