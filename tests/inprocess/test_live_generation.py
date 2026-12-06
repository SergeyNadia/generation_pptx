"""Этап 7, live (метка live, вручную): один настоящий прогон сценария 1 через провайдера.

    OPENROUTER_API_KEY=… ORCHESTRATOR_MODEL=… SLIDE_WRITER_MODEL=… \\
    uv run pytest -m live tests/inprocess/test_live_generation.py -s

Проверяет, что настоящие модели возвращают план и слайды, проходящие схемы backend,
и что стоимость задачи укладывается в бюджет 0.20 USD.
"""

import os
from decimal import Decimal

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.pptx_builder import describe
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from llm_service.main import create_app as create_llm
from llm_service.main import make_provider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.server import ServiceState, build_server
from pydantic import SecretStr

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not all(
            os.environ.get(k)
            for k in ("OPENROUTER_API_KEY", "ORCHESTRATOR_MODEL", "SLIDE_WRITER_MODEL")
        ),
        reason="нужны OPENROUTER_API_KEY, ORCHESTRATOR_MODEL, SLIDE_WRITER_MODEL",
    ),
]


def test_live_scenario_1() -> None:
    llm_settings = LlmSettings(llm_service_token=SecretStr("t"), llm_provider_mode="real")
    service = LlmService(
        llm_settings,
        build_roles(llm_settings),
        make_provider(llm_settings),
        MemoryUsageStore(),
        MemoryTracer(),
        LocalToolCaller(build_server(ServiceState())),
    )
    with TestClient(create_llm(llm_settings, run_startup=False, service=service)) as llm:
        files = MemoryFileStore()
        container = Container(
            BackendSettings(env="test", jwt_secret=SecretStr("s" * 40)),
            MemoryRepository(),
            files,
            HttpModelClient("http://llm", "t", client=llm),
            checkpointer=InMemorySaver(),
        )
        job = container.repo.create_job("live", "Короткая презентация про историю чая на 3 слайда")
        container.repo.update_job("live", job.id, scenario="generate", status="queued")
        done = container.runner().run("live", job.id)
    assert done.status == "succeeded", done.error
    assert done.cost_usd <= Decimal("0.20")
    presentation = container.repo.get_presentation("live", done.presentation_id)
    version = container.repo.get_version("live", presentation.current_version_id)
    deck = describe(files.get(version.file_key))
    tokens = f"{done.tokens_in}+{done.tokens_out}"
    print(f"\nслайдов: {len(deck)}, стоимость: {done.cost_usd} USD, токены: {tokens}")
    assert 2 <= len(deck) <= 20
    assert all(slide["title"] for slide in deck)
