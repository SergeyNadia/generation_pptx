"""Режим C (раздел 10.3): pptxgen как библиотека внутри своего проекта.

Ядро backend (`app.core`) работает через четыре порта — Repository, FileStore, ModelClient
и RunContext. Проект-хозяин подставляет свои реализации: здесь — встроенные реализации
«в памяти» и фейковая модель, поэтому пример работает без сети и ключей:

    uv run --package pptxgen-backend python examples/library_mode.py out.pptx

В своём проекте вместо них: Repository поверх своей БД (контрактные тесты —
services/backend/tests/contracts), FileStore поверх своего хранилища, ModelClient —
McpModelClient к шлюзу mcp (права, ключи провайдера и Qdrant остаются в mcp и llm)
или своя реализация.
"""

import sys
from pathlib import Path

from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.settings import Settings
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr


def make_presentation(owner_id: str, request: str) -> bytes:
    settings = Settings(env="dev", jwt_secret=SecretStr("library-mode-" + "x" * 32))
    files = MemoryFileStore()  # ← свой FileStore
    repo = MemoryRepository()  # ← свой Repository
    models = FakeModelClient(files)  # ← McpModelClient(mcp_url, signer) или свой ModelClient
    container = Container(settings, repo, files, models, checkpointer=InMemorySaver())

    submitted = container.jobs.submit(owner_id, request, [])  # Security Gate и роутер
    job = container.runner().run(owner_id, submitted.job.id)  # граф генерации
    if job.status != "succeeded" or job.presentation_id is None:
        raise RuntimeError(f"задача {job.status}: {job.error}")
    presentation = repo.get_presentation(owner_id, job.presentation_id)
    current = presentation.current_version_id if presentation else None
    version = repo.get_version(owner_id, current) if current else None
    if version is None:
        raise RuntimeError("у презентации нет текущей версии")
    return files.get(version.file_key)


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "library-mode.pptx")
    data = make_presentation("host-user-1", "Сделай презентацию на 4 слайда про режим библиотеки")
    target.write_bytes(data)
    print(f"{target}: {len(data)} байт")
