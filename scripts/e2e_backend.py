"""backend для e2e-тестов frontend (Playwright) — режим fake без llm, mcp и баз.

Настоящее приложение backend (API, роутер, Security Gate, граф генерации, правка, проверки)
с портами в памяти: MemoryRepository, хранилище файлов с HTTP-ссылками на этот же процесс,
FakeModelClient (валидный JSON по схемам, фейковые разбор документов и рендер PNG).
Маркеры в тексте запроса для сценариев отказа: «#budget» — исчерпан бюджет на втором
слайде. Editor-агент сценария 2 добавляет заметки к первому слайду.

    uv run python scripts/e2e_backend.py --port 8000 --fixtures services/frontend/e2e/fixtures

Пишет тестовые файлы (pdf с текстом, pptx, pdf с EICAR) в каталог --fixtures.
Только для тестов: секреты здесь фиксированные, данные живут до остановки процесса.
"""

import argparse
import base64
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import uvicorn
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.keys import validate_key
from app.core.ports import BudgetExceededError, RunContext
from app.core.pptx_builder import BuiltSlide, build_presentation
from app.core.schemas import SlideSpec
from app.main import create_app
from app.settings import Settings
from fastapi import HTTPException
from fastapi.responses import Response
from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts.llm_api import ChatResponse, Usage
from pydantic import SecretStr

REPORT = (
    "Выручка компании за 2025 год выросла на двенадцать процентов благодаря продажам "
    "в регионах. Склад в Казани введён в эксплуатацию, время доставки по Поволжью "
    "сократилось до двух дней. Текучесть персонала снизилась с восемнадцати до одиннадцати "
    "процентов после программы наставничества."
)
EICAR = base64.b64decode(
    "WDVPIVAlQEFQWzRcUFpYNTQoUF4pN0NDKTd9JEVJQ0FSLVNUQU5EQVJELUFOVElWSVJVUy1URVNULUZJTEUhJEgrSCo="
)


def pdf(body: bytes) -> bytes:
    return b"%PDF-1.7\n1 0 obj << >> stream\n" + body + b"\nendstream endobj\n%%EOF\n"


class HttpFiles(MemoryFileStore):
    """Подписанные ссылки — на этот же процесс (/e2e-files/…), чтобы браузер их загрузил."""

    def __init__(self, base: str) -> None:
        super().__init__()
        self.base = base

    def presign_get(self, key: str, ttl_s: int, download_name: str | None = None) -> str:
        expires = int(time.time()) + ttl_s
        name = f"&name={quote(download_name)}" if download_name else ""
        return f"{self.base}/e2e-files/{quote(validate_key(key))}?expires={expires}{name}"


class E2EModels(FakeModelClient):
    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        request = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        if "#budget" in request and ctx.step == "slide:2":
            raise BudgetExceededError("бюджет запуска 0.20 USD исчерпан")
        if ctx.step == "edit:plan":
            plan = {"operations": [{"op": "set_notes", "slide": 1, "notes": "Заметки из e2e"}]}
            return ChatResponse(content=json.dumps(plan), model="e2e", usage=Usage())
        return super().chat(ctx, role, messages, **kw)


def write_fixtures(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / "report.pdf").write_bytes(pdf(b"BT /F1 12 Tf (" + REPORT.encode() + b") Tj ET"))
    (target / "eicar.pdf").write_bytes(pdf(EICAR))
    specs = [
        SlideSpec(title="Отчёт", layout="title", bullets=[{"text": "2025"}]),
        SlideSpec(title="Итоги", bullets=[{"text": "Выручка выросла"}]),
    ]
    (target / "deck.pptx").write_bytes(
        build_presentation("Отчёт", [BuiltSlide(s) for s in specs]).data
    )


def build(port: int) -> Any:
    settings = Settings(env="test", jwt_secret=SecretStr("e2e-" + "s" * 40), job_workers=2)
    files = HttpFiles(f"http://127.0.0.1:{port}")
    container = Container(
        settings,
        MemoryRepository(),
        files,
        E2EModels(files),
        checkpointer=InMemorySaver(),
        background=True,  # как в production: задача идёт в фоне, статусы — по SSE
    )
    app = create_app(settings, run_startup=False, container=container)

    @app.get("/e2e-files/{key:path}", include_in_schema=False)
    def serve(key: str, expires: int) -> Response:
        if expires < time.time():
            raise HTTPException(403, "ссылка истекла")
        try:
            data = files.get(validate_key(key))
        except (LookupError, ValueError) as error:
            raise HTTPException(404, "нет файла") from error
        media = "image/png" if key.endswith(".png") else "application/octet-stream"
        return Response(data, media_type=media)

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--fixtures", type=Path, required=True)
    args = parser.parse_args()
    write_fixtures(args.fixtures)
    uvicorn.run(build(args.port), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
