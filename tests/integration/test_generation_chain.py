"""Интеграция: генерация через mcp → llm (fake-провайдер) с чекпоинтами в Postgres.

backend (JobRunner, SqlRepository, PostgresSaver на пуле соединений — как в production) →
McpModelClient → mcp (права у backend по HTTP) → llm (/v1/chat по схемам backend, учёт
расхода). Задача падает на втором слайде (mcp недоступен), затем продолжается с чекпоинта.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.mcp_client import McpModelClient
from app.adapters.memory import MemoryFileStore
from app.adapters.sql_repository import SqlRepository
from app.api.deps import Container
from app.core.ports import ModelServiceError, RunContext
from app.core.pptx_builder import describe
from app.db import migrate
from app.db.engine import make_engine
from app.main import make_checkpointer
from app.settings import Settings as BackendSettings
from pptxgen_contracts.llm_api import ChatResponse
from pptxgen_contracts.testing import signer
from pydantic import SecretStr
from stack import build_stack

pytestmark = pytest.mark.integration


class Flaky(McpModelClient):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fail_step: str | None = "slide:2"
        self.steps: list[str] = []

    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        self.steps.append(ctx.step)
        if ctx.step == self.fail_step:
            self.fail_step = None
            raise ModelServiceError("mcp_unavailable", "ConnectError")
        return super().chat(ctx, role, messages, **kw)


@pytest.fixture
def env(pg: Any) -> Iterator[dict[str, Any]]:
    settings = BackendSettings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        app_db_password=SecretStr(pg.app_password),
        jwt_secret=SecretStr("s" * 40),
    )
    engine = make_engine(settings)
    migrate.upgrade(engine)
    migrate.setup_checkpointer(settings.checkpoints_conninfo())
    checkpointer, pool = make_checkpointer(settings.checkpoints_conninfo())
    files = MemoryFileStore()
    stack = build_stack(files=files, repo=SqlRepository(engine), checkpointer=checkpointer)
    models = Flaky(stack.settings.mcp_url, signer("backend"), 60)
    stack.container.models = models
    owner = stack.user(f"alice-{uuid.uuid4().hex[:6]}")
    yield {
        "container": stack.container,
        "models": models,
        "usage": stack.usage,
        "files": files,
        "owner": owner,
    }
    stack.close()
    pool.close()
    engine.dispose()


def test_generation_resumes_from_postgres_checkpoint(env: dict[str, Any]) -> None:
    container: Container = env["container"]
    models: Flaky = env["models"]
    OWNER = env["owner"]
    job = container.repo.create_job(OWNER, "Презентация про чай на 3 слайда")
    container.repo.update_job(OWNER, job.id, scenario="generate", status="queued")

    first = container.runner().run(OWNER, job.id)
    assert first.status == "failed"
    assert first.error.startswith("mcp_unavailable")
    assert models.steps == ["plan", "slide:1", "slide:2"]

    container.repo.update_job(OWNER, job.id, status="queued")
    second = container.runner().run(OWNER, job.id)  # новый runner — как после перезапуска
    assert second.status == "succeeded", second.error
    assert models.steps[3:] == ["slide:2", "slide:3"]  # план и слайд 1 из чекпоинта
    assert second.tokens_in > 0  # итог расхода из llm через mcp (usage по run_id)
    run_entries = [e for e in env["usage"].entries if e.run_id == str(second.run_id)]
    assert len(run_entries) == 4  # план + 3 слайда, упавший вызов до llm не дошёл

    presentation = container.repo.get_presentation(OWNER, second.presentation_id)
    version = container.repo.get_version(OWNER, presentation.current_version_id)
    deck = describe(env["files"].get(version.file_key))
    assert len(deck) == 3
    assert version.slide_count == 3
    assert version.job_id == job.id


def test_unknown_job_thread_is_isolated(env: dict[str, Any]) -> None:
    """Чекпоинт привязан к id задачи: новая задача начинает с плана, а не с чужого слайда."""
    container: Container = env["container"]
    OWNER = env["owner"]
    job = container.repo.create_job(OWNER, "Доклад на 2 слайда")
    container.repo.update_job(OWNER, job.id, scenario="generate", status="queued")
    env["models"].fail_step = None
    done = container.runner().run(OWNER, job.id)
    assert done.status == "succeeded", done.error
    assert env["models"].steps[0] == "plan"
    assert uuid.UUID(str(done.presentation_id))
