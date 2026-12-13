"""Этап 3, «живой» тест (метка live, не в обязательном CI): настоящий провайдер по ключу.

Запуск: OPENROUTER_API_KEY=… SLIDE_WRITER_MODEL=… uv run pytest -m live
Проверяет structured output на маленьком запросе; стоимость — доли цента.
"""

import asyncio
import json
import os

import pytest
from models_service.provider import HttpProvider
from models_service.roles import build_roles
from models_service.settings import Settings
from pydantic import SecretStr

pytestmark = pytest.mark.live


@pytest.mark.skipif(
    not (os.environ.get("OPENROUTER_API_KEY") and os.environ.get("SLIDE_WRITER_MODEL")),
    reason="нужны OPENROUTER_API_KEY и SLIDE_WRITER_MODEL",
)
def test_real_structured_output() -> None:
    settings = Settings(
        llm_provider_mode="real",
        openrouter_api_key=SecretStr(os.environ["OPENROUTER_API_KEY"]),
        slide_writer_model=os.environ["SLIDE_WRITER_MODEL"],
    )
    role = build_roles(settings)["slide-writer"]
    schema = {
        "type": "object",
        "properties": {"title": {"type": "string"}},
        "required": ["title"],
        "additionalProperties": False,
    }
    body = {
        "messages": [{"role": "user", "content": "Заголовок слайда про кофе, 3 слова. JSON."}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "Title", "schema": schema, "strict": True},
        },
        "max_tokens": 60,
        "temperature": 0,
    }

    async def run() -> None:
        provider = HttpProvider(60, 1)
        try:
            result = await provider.chat(role, body)
        finally:
            await provider.aclose()
        assert json.loads(result.content or "")["title"]
        assert result.tokens_in > 0
        assert result.cost_usd is not None, "OpenRouter не вернул usage.cost"

    asyncio.run(run())
