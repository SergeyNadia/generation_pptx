"""Режим C (раздел 10.3): pptxgen как библиотека внутри своего проекта.

backend (`app.core`) работает через порты — Repository, FileStore, LlmClient и RunContext.
Проект-хозяин подставляет свои реализации: здесь — встроенные реализации «в памяти» и
фейковый llm, поэтому пример работает без сети и ключей (фейк отдаёт заготовку .pptx с нужным
числом слайдов; настоящий файл собирает mcp, когда llm — HttpLlmClient к сервису llm):

    uv run --package pptxgen-backend python examples/library_mode.py out.pptx

В своём проекте вместо них: Repository поверх своей БД (контрактные тесты —
backend/tests/contracts), FileStore поверх своего хранилища, LlmClient — HttpLlmClient
к сервису llm (Core Engine; модели, инструменты, ключи провайдера и Qdrant остаются в llm,
models и mcp) или своя реализация.
"""

import sys
from pathlib import Path

from app.adapters.memory import FakeLlmClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.settings import Settings
from pydantic import SecretStr


def make_presentation(owner_id: str, request: str) -> bytes:
    settings = Settings(env="dev", jwt_secret=SecretStr("library-mode-" + "x" * 32))
    files = MemoryFileStore()  # ← свой FileStore
    repo = MemoryRepository()  # ← свой Repository
    llm = FakeLlmClient(files)  # ← HttpLlmClient(llm_url, signer) или свой LlmClient
    container = Container(settings, repo, files, llm, autostart=False)

    submitted = container.jobs.submit(owner_id, request, [])  # Security Gate и роутер
    job = container.run_job(owner_id, submitted.job.id)  # задача уходит в llm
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
