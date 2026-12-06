"""Этап 7, интеграция: генерация через настоящий llm (fake-провайдер) с чекпоинтами в Postgres.

backend (JobRunner, SqlRepository, PostgresSaver на пуле соединений — как в production) →
HttpModelClient → llm (/v1/chat по схемам backend, учёт расхода) → mcp. Задача падает на
втором слайде (llm недоступен), затем продолжается с чекпоинта в базе checkpoints.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.llm_client import HttpModelClient
from app.adapters.memory import MemoryFileStore
from app.adapters.sql_repository import SqlRepository
from app.api.deps import Container
from app.core.ports import ModelServiceError, RunContext
from app.core.pptx_builder import describe
from app.db import migrate
from app.db.engine import make_engine
from app.main import make_checkpointer
from app.settings import Settings as BackendSettings
from fastapi.testclient import TestClient
from llm_service.main import create_app as create_llm
from llm_service.provider import FakeProvider
from llm_service.roles import build_roles
from llm_service.service import LlmService
from llm_service.settings import Settings as LlmSettings
from llm_service.tools import LocalToolCaller
from llm_service.tracing import MemoryTracer
from llm_service.usage import MemoryUsageStore
from mcp_service.server import ServiceState, build_server
from pptxgen_contracts.llm_api import ChatResponse
from pydantic import SecretStr

pytestmark = pytest.mark.integration
TOKEN = "gen-token"
OWNER = "alice"


class Flaky(HttpModelClient):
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
            raise ModelServiceError("llm_unavailable", "ConnectError")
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
    usage = MemoryUsageStore()
    llm_settings = LlmSettings(llm_service_token=SecretStr(TOKEN), llm_provider_mode="fake")
    service = LlmService(
        llm_settings,
        build_roles(llm_settings),
        FakeProvider(),
        usage,
        MemoryTracer(),
        LocalToolCaller(build_server(ServiceState())),
    )
    with TestClient(create_llm(llm_settings, run_startup=False, service=service)) as llm:
        models = Flaky("http://llm", TOKEN, client=llm)
        files = MemoryFileStore()
        container = Container(
            settings, SqlRepository(engine), files, models, checkpointer=checkpointer
        )
        yield {"container": container, "models": models, "usage": usage, "files": files}
    pool.close()
    engine.dispose()


def test_generation_resumes_from_postgres_checkpoint(env: dict[str, Any]) -> None:
    container: Container = env["container"]
    models: Flaky = env["models"]
    job = container.repo.create_job(OWNER, "Презентация про чай на 3 слайда")
    container.repo.update_job(OWNER, job.id, scenario="generate", status="queued")

    first = container.runner().run(OWNER, job.id)
    assert first.status == "failed"
    assert first.error.startswith("llm_unavailable")
    assert models.steps == ["plan", "slide:1", "slide:2"]

    container.repo.update_job(OWNER, job.id, status="queued")
    second = container.runner().run(OWNER, job.id)  # новый runner — как после перезапуска
    assert second.status == "succeeded", second.error
    assert models.steps[3:] == ["slide:2", "slide:3"]  # план и слайд 1 из чекпоинта
    assert second.tokens_in > 0  # итог расхода из llm (usage по run_id)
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
    job = container.repo.create_job(OWNER, "Доклад на 2 слайда")
    container.repo.update_job(OWNER, job.id, scenario="generate", status="queued")
    env["models"].fail_step = None
    done = container.runner().run(OWNER, job.id)
    assert done.status == "succeeded", done.error
    assert env["models"].steps[0] == "plan"
    assert uuid.UUID(str(done.presentation_id))
