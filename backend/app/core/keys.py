"""Ключи объектов в SeaweedFS (S3): префиксы и защита от обхода путей.

Ключ строит только backend; пользовательские имена файлов в ключ не попадают.
Ключ из любого внешнего источника (БД, ответ llm, параметр запроса) проходит validate_key.
"""

import re
import uuid

from pptxgen_contracts.storage_keys import PREFIXES, InvalidKeyError, validate_key

_OWNER = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EXTENSION = re.compile(r"^\.[a-z0-9]{1,8}$")

__all__ = ["PREFIXES", "InvalidKeyError", "validate_key"]


def validate_owner_id(owner_id: str) -> str:
    if not _OWNER.match(owner_id):
        raise InvalidKeyError("недопустимый owner_id")
    return owner_id


def _extension(ext: str) -> str:
    ext = ext.lower()
    if not _EXTENSION.match(ext):
        raise InvalidKeyError(f"недопустимое расширение: {ext!r}")
    return ext


def upload_key(owner_id: str, job_id: uuid.UUID, ext: str) -> str:
    """uploads/<owner>/<job>/<случайное имя><ext> — карантин, новое имя (раздел 5.1)."""
    owner = validate_owner_id(owner_id)
    return validate_key(f"uploads/{owner}/{job_id}/{uuid.uuid4().hex}{_extension(ext)}")


def version_key(owner_id: str, presentation_id: uuid.UUID, version_id: uuid.UUID) -> str:
    owner = validate_owner_id(owner_id)
    return validate_key(f"versions/{owner}/{presentation_id}/{version_id}.pptx")


def preview_key(owner_id: str, version_id: uuid.UUID, slide_no: int) -> str:
    owner = validate_owner_id(owner_id)
    if slide_no < 1:
        raise InvalidKeyError("номер слайда начинается с 1")
    return validate_key(f"previews/{owner}/{version_id}/{slide_no:03d}.png")


def parsed_key(owner_id: str, document_id: uuid.UUID) -> str:
    owner = validate_owner_id(owner_id)
    return validate_key(f"parsed/{owner}/{document_id}.json")


def owner_of(key: str) -> str:
    """owner_id из ключа (второй сегмент). Для проверки, что ключ принадлежит пользователю."""
    parts = validate_key(key).split("/")
    return parts[1]
