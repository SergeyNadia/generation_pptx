"""Ключи сервисов для тестов: одна пара Ed25519 на сервис на весь прогон pytest.

В production ключи генерирует scripts/gen_service_keys.py в .env; здесь — в памяти.
"""

from functools import cache
from typing import Any

from pptxgen_contracts.service_auth import ServiceTokenSigner, generate_keypair

SERVICES = ("backend", "worker", "llm", "mcp")


@cache
def keypair(service: str) -> tuple[str, str]:
    """(закрытый, открытый) ключ сервиса для тестов."""
    return generate_keypair()


def private_key(service: str) -> str:
    return keypair(service)[0]


def trusted(*services: str) -> str:
    """Строка TRUSTED_SERVICE_KEYS: «backend:<pub>,worker:<pub>»."""
    return ",".join(f"{name}:{keypair(name)[1]}" for name in services)


def signer(service: str) -> ServiceTokenSigner:
    return ServiceTokenSigner(service, private_key(service))


def auth(
    service: str,
    audience: str,
    subject: str,
    scope: tuple[str, ...] = (),
    **context: Any,
) -> dict[str, str]:
    """Заголовок Authorization с токеном сервиса."""
    return signer(service).header(audience, subject, scope=scope, context=context or None)
