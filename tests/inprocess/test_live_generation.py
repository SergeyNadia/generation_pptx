"""Live (метка live, вручную): один настоящий прогон сценария 1: backend → llm → models →
провайдер, сборка — mcp.

    OPENROUTER_API_KEY=… ORCHESTRATOR_MODEL=… SLIDE_WRITER_MODEL=… \\
    uv run pytest -m live tests/inprocess/test_live_generation.py -s

Проверяет, что настоящие модели возвращают план и слайды, проходящие схемы Core Engine,
и что стоимость задачи укладывается в бюджет 0.20 USD.
"""

import os
from decimal import Decimal

import pytest
from mcp_service.decks.builder import describe
from models_service.main import make_provider
from models_service.settings import Settings as ModelsSettings
from stack import build_stack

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
    provider = make_provider(ModelsSettings(llm_provider_mode="real"))
    stack = build_stack(models_settings={"llm_provider_mode": "real"}, provider=provider)
    try:
        owner = stack.user("live")
        repo = stack.container.repo
        job = repo.create_job(owner, "Короткая презентация про историю чая на 3 слайда")
        repo.update_job(owner, job.id, scenario="generate", status="queued")
        done = stack.container.run_job(owner, job.id)
    finally:
        stack.close()
    assert done.status == "succeeded", done.error
    assert done.cost_usd <= Decimal("0.20")
    presentation = repo.get_presentation(owner, done.presentation_id)
    version = repo.get_version(owner, presentation.current_version_id)
    deck = describe(stack.container.files.get(version.file_key))
    tokens = f"{done.tokens_in}+{done.tokens_out}"
    print(f"\nслайдов: {len(deck)}, стоимость: {done.cost_usd} USD, токены: {tokens}")
    assert 2 <= len(deck) <= 20
    assert all(slide["title"] for slide in deck)
