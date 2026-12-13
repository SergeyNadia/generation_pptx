"""Интеграция: генерация backend → llm → models и mcp с базами в Postgres (уровень 3).

backend — SqlRepository (база app); llm — чекпоинты LangGraph в базе checkpoints (PostgresSaver
на пуле, как в production) и учёт расходов в базе llm (UsageStore), обе под llm_user. Задача
падает на втором слайде (models недоступен), backend повторяет её — граф продолжает с чекпоинта.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.adapters.memory import MemoryFileStore
from app.adapters.sql_repository import SqlRepository
from app.api.deps import Container
from app.db import migrate as app_migrate
from app.db.engine import make_engine
from app.settings import Settings as BackendSettings
from llm_engine.db import migrate as llm_migrate
from llm_engine.ports import RunContext, ServiceError
from llm_engine.settings import Settings as LlmSettings
from llm_engine.usage import UsageStore
from mcp_service.decks.builder import describe
from pydantic import SecretStr
from stack import build_stack

pytestmark = pytest.mark.integration


@pytest.fixture
def env(pg: Any) -> Iterator[dict[str, Any]]:
    backend = BackendSettings(
        env="test",
        pg_host=pg.host,
        pg_port=pg.port,
        app_db_password=SecretStr(pg.app_password),
        jwt_secret=SecretStr("s" * 40),
    )
    app_engine = make_engine(backend)
    app_migrate.upgrade(app_engine)
    llm = LlmSettings(pg_host=pg.host, pg_port=pg.port, llm_db_password=SecretStr(pg.llm_password))
    llm_engine = llm_migrate.make_engine(llm)
    llm_migrate.upgrade(llm_engine)
    conninfo = llm.checkpoints_conninfo()
    llm_migrate.setup_checkpointer(conninfo)
    checkpointer, pool = llm_migrate.make_checkpointer(conninfo)
    files = MemoryFileStore()
    usage = UsageStore(llm_engine)
    stack = build_stack(
        files=files, repo=SqlRepository(app_engine), checkpointer=checkpointer, usage=usage
    )
    steps: list[str] = []
    fail = {"step": "slide:2"}
    original = stack.gateway.chat

    def chat(ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any) -> Any:
        steps.append(ctx.step)
        if ctx.step == fail["step"]:
            fail["step"] = ""
            raise ServiceError("models_unavailable", "ConnectError")
        return original(ctx, role, messages, **kw)

    stack.gateway.chat = chat  # type: ignore[method-assign]
    owner = stack.user(f"alice-{uuid.uuid4().hex[:6]}")
    yield {
        "container": stack.container,
        "steps": steps,
        "fail": fail,
        "usage": usage,
        "files": files,
        "owner": owner,
    }
    stack.close()
    pool.close()
    app_engine.dispose()
    llm_engine.dispose()


def test_generation_resumes_from_postgres_checkpoint(env: dict[str, Any]) -> None:
    container: Container = env["container"]
    owner = env["owner"]
    job = container.repo.create_job(owner, "Презентация про чай на 3 слайда")
    container.repo.update_job(owner, job.id, scenario="generate", status="queued")

    first = container.run_job(owner, job.id)
    assert first.status == "failed"
    assert first.error.startswith("models_unavailable")
    assert env["steps"] == ["plan", "slide:1", "slide:2"]

    container.repo.update_job(owner, job.id, status="queued")
    second = container.run_job(owner, job.id)  # повторная доставка задачи
    assert second.status == "succeeded", second.error
    assert env["steps"][3:] == ["slide:2", "slide:3"]  # план и слайд 1 из чекпоинта
    assert second.run_id == first.run_id
    summary = env["usage"].summary(str(second.run_id), owner)
    assert summary.calls == 4  # план + 3 слайда в базе llm; упавший вызов до models не дошёл
    assert second.tokens_in == summary.tokens_in  # итог расхода пришёл в backend событием

    presentation = container.repo.get_presentation(owner, second.presentation_id)
    version = container.repo.get_version(owner, presentation.current_version_id)
    deck = describe(env["files"].get(version.file_key))
    assert len(deck) == 3
    assert version.slide_count == 3
    assert version.job_id == job.id
    assert presentation.id == uuid.uuid5(job.id, "presentation")


def test_unknown_job_thread_is_isolated(env: dict[str, Any]) -> None:
    """Чекпоинт привязан к id задачи: новая задача начинает с плана, а не с чужого слайда."""
    container: Container = env["container"]
    owner = env["owner"]
    job = container.repo.create_job(owner, "Доклад на 2 слайда")
    container.repo.update_job(owner, job.id, scenario="generate", status="queued")
    env["fail"]["step"] = ""
    done = container.run_job(owner, job.id)
    assert done.status == "succeeded", done.error
    assert env["steps"][0] == "plan"
