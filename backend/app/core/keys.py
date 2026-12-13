"""Ключи объектов в SeaweedFS (S3): префиксы и защита от обхода путей.

Ключ строит только backend; пользовательские имена файлов в ключ не попадают.
Ключ из любого внешнего источника (БД, итог задачи от llm, параметр запроса) проходит
validate_key.
"""

import re
import uuid

from pptxgen_contracts.storage_keys import (
    PREFIXES,
    InvalidKeyError,
    owner_of,
    preview_key,
    validate_key,
    validate_owner_id,
    version_key,
)

_EXTENSION = re.compile(r"^\.[a-z0-9]{1,8}$")

__all__ = [
    "PREFIXES",
    "InvalidKeyError",
    "owner_of",
    "preview_key",
    "validate_key",
    "validate_owner_id",
    "version_key",
]


def _extension(ext: str) -> str:
    ext = ext.lower()
    if not _EXTENSION.match(ext):
        raise InvalidKeyError(f"недопустимое расширение: {ext!r}")
    return ext


def upload_key(owner_id: str, job_id: uuid.UUID, ext: str) -> str:
    """uploads/<owner>/<job>/<случайное имя><ext> — карантин, новое имя (раздел 5.1)."""
    owner = validate_owner_id(owner_id)
    return validate_key(f"uploads/{owner}/{job_id}/{uuid.uuid4().hex}{_extension(ext)}")


def parsed_key(owner_id: str, document_id: uuid.UUID) -> str:
    owner = validate_owner_id(owner_id)
    return validate_key(f"parsed/{owner}/{document_id}.json")
