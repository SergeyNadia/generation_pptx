"""Общие заготовки тестов llm: контекст запуска, загрузки задачи, FakeServices."""

import uuid
from decimal import Decimal
from typing import Any

import httpx
from fastapi.testclient import TestClient
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext
from pptxgen_contracts.engine_api import JobDocument

OWNER = "alice"
JOB = uuid.UUID("00000000-0000-4000-8000-0000000000aa")


def ctx(
    job: uuid.UUID = JOB, owner: str = OWNER, step: str = "test", budget: str = "0.20"
) -> RunContext:
    return RunContext(owner, uuid.uuid4(), job, Decimal(budget), step=step)


def upload(
    services: FakeServices,
    name: str,
    content: str | bytes,
    job: uuid.UUID = JOB,
    owner: str = OWNER,
) -> JobDocument:
    """Файл в «хранилище» фейка mcp и описание загрузки, как его присылает backend."""
    document_id = uuid.uuid4()
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else "bin"
    key = f"uploads/{owner}/{job}/{document_id.hex}.{extension}"
    services.files[key] = content.encode() if isinstance(content, str) else content
    return JobDocument(
        id=document_id, filename=name, media_type="application/octet-stream", upload_key=key
    )


def tools(services: FakeServices) -> list[str]:
    """Имена вызванных инструментов mcp и моделей по порядку."""
    return [name for _, name, _ in services.calls]


class AppTransport(httpx.BaseTransport):
    """Синхронный httpx-транспорт к ASGI-приложению (models или mcp в процессе)."""

    def __init__(self, app: Any) -> None:
        self.client = TestClient(app)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        answer = self.client.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.read(),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
        )
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
