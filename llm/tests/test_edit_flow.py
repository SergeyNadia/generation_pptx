"""Сценарий 2 в llm (схема 3.3): inspect_pptx → план правок Editor → dry_run → edit_pptx.

Editor-агент — сценарий ответов роли orchestrator; инструменты mcp — FakeServices. Байтовую
неизменность нетронутых слайдов проверяют тесты mcp (decks) и сквозной тест в tests/inprocess.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from engine_kit import OWNER, ctx, tools, upload
from llm_engine.core.context import ContextBuilder
from llm_engine.core.edit_service import EditConfig, EditService
from llm_engine.core.generation import GenerationConfig, Generator
from llm_engine.core.ingest import DocumentPipeline
from llm_engine.core.runner import JobRunner, RunnerConfig
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext
from pptxgen_contracts.engine_api import JobEvent, JobRequest
from pptxgen_contracts.models_api import ChatResponse, Usage
from pptxgen_contracts.storage_keys import version_key

Script = Callable[[list[dict[str, Any]], int], str]


class Editor(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self.script: Script | None = None
        self.attempts = 0

    def chat(
        self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any
    ) -> ChatResponse:
        if role == "orchestrator" and ctx.step == "edit:plan" and self.script is not None:
            self.attempts += 1
            content = self.script(messages, self.attempts)
            return ChatResponse(content=content, model="s", usage=Usage())
        return super().chat(ctx, role, messages, **kw)


def ops(*operations: dict[str, Any]) -> str:
    return json.dumps({"operations": list(operations)}, ensure_ascii=False)


class Env:
    def __init__(self) -> None:
        self.services = Editor()
        self.job_id = uuid.uuid4()
        self.presentation_id = uuid.uuid4()
        documents = DocumentPipeline(self.services)
        generator = Generator(
            self.services, documents, ContextBuilder(self.services), GenerationConfig()
        )
        editor = EditService(self.services, EditConfig(json_retries=2, max_slides=5))
        self.runner = JobRunner(self.services, generator, RunnerConfig(), editor=editor)
        self.events: list[JobEvent] = []

    def edit_upload(self, text: str) -> JobEvent:
        """Правка загруженного .pptx: версия 1 — копия загрузки, версия 2 — правка."""
        document = upload(self.services, "Отчёт.pptx", b"PK fake", job=self.job_id)
        request = JobRequest(
            scenario="edit",
            engine="graph",
            request_text=text,
            presentation_id=self.presentation_id,
            version_id=uuid.uuid5(self.job_id, "version"),
            source_key=document.upload_key,
            source_version_id=uuid.uuid5(self.job_id, "source"),
            title="Отчёт",
        )
        return self.runner.run(ctx(self.job_id), request, self.events.append)

    def edit_version(self, text: str, parent: uuid.UUID, source_key: str) -> JobEvent:
        job_id = uuid.uuid4()
        request = JobRequest(
            scenario="edit",
            engine="graph",
            request_text=text,
            presentation_id=self.presentation_id,
            version_id=uuid.uuid5(job_id, "version"),
            source_key=source_key,
            parent_version_id=parent,
        )
        return self.runner.run(ctx(job_id), request, self.events.append)


def test_edit_upload_creates_copy_and_new_version() -> None:
    env = Env()
    env.services.script = lambda messages, n: ops(
        {"op": "replace_text", "slide": 3, "find": "Текст 3", "replace": "Новый текст"}
    )
    final = env.edit_upload("На третьем слайде замени текст")
    assert final.type == "result", final.error
    assert final.result is not None
    copy, edited = final.result.versions
    assert copy.id == uuid.uuid5(env.job_id, "source")
    assert copy.file_key == version_key(OWNER, env.presentation_id, copy.id)
    assert copy.parent_version_id is None
    assert edited.parent_version_id == copy.id
    assert edited.operations[0]["op"] == "replace_text"
    assert copy.slide_hashes[:2] == edited.slide_hashes[:2]
    assert copy.slide_hashes[2] != edited.slide_hashes[2]
    assert env.services.decks[edited.file_key][2]["texts"] == ["Новый текст"]
    assert tools(env.services)[0] == "inspect_pptx"
    steps = [(step, name, args.get("dry_run")) for step, name, args in env.services.calls
             if name == "edit_pptx"]  # fmt: skip
    assert steps == [("edit:check", "edit_pptx", True), ("edit:apply", "edit_pptx", None)]


def test_editor_retry_after_bad_index() -> None:
    env = Env()

    def script(messages: list[dict[str, Any]], attempt: int) -> str:
        if attempt == 1:
            return ops({"op": "delete_slide", "slide": 9})
        assert "слайд 9 из 3" in messages[-1]["content"]  # причина ушла агенту
        return ops(
            {"op": "delete_slide", "slide": 2},
            {"op": "set_notes", "slide": 1, "notes": "Новые заметки"},
        )

    env.services.script = script
    final = env.edit_upload("Удали второй слайд")
    assert final.type == "result", final.error
    assert final.result is not None
    deck = env.services.decks[final.result.versions[-1].file_key]
    assert [s["title"] for s in deck] == ["Слайд 1", "Слайд 3"]
    assert deck[0]["notes"] == "Новые заметки"
    assert final.result.versions[-1].slide_count == 2


def test_operations_outside_whitelist_exhaust_retries_no_version() -> None:
    env = Env()
    env.services.script = lambda messages, n: json.dumps(
        {"operations": [{"op": "run_macro", "slide": 1}]}
    )
    final = env.edit_upload("Запусти макрос")
    assert final.error is not None
    assert final.error.code == "invalid_json"
    assert env.services.attempts == 3
    assert "edit:apply" not in [step for step, *_ in env.services.calls]


def test_dry_run_refusal_goes_back_to_editor() -> None:
    env = Env()
    answers = iter([False, True])
    original = env.services._tool_edit_pptx

    def edit(ctx: RunContext, **arguments: Any) -> dict[str, Any]:
        if arguments.get("dry_run") and not next(answers):
            return {"ok": False, "error": "фигура «Title 9» не найдена"}
        return original(ctx, **arguments)

    env.services._tool_edit_pptx = edit  # type: ignore[method-assign]
    seen: list[str] = []

    def script(messages: list[dict[str, Any]], attempt: int) -> str:
        seen.append(messages[-1]["content"])
        return ops({"op": "set_notes", "slide": 1, "notes": "x"})

    env.services.script = script
    assert env.edit_upload("заметки").type == "result"
    assert "Title 9" in seen[1]


def test_edit_saved_version_uses_parent_and_no_copy() -> None:
    env = Env()
    env.services.script = lambda messages, n: ops({"op": "set_notes", "slide": 1, "notes": "x"})
    first = env.edit_upload("заметки")
    assert first.result is not None
    current = first.result.versions[-1]
    second = env.edit_version("ещё раз", current.id, current.file_key)
    assert second.result is not None
    [version] = second.result.versions
    assert version.parent_version_id == current.id
    inspect = [a for _, n, a in env.services.calls if n == "inspect_pptx"][-1]
    assert inspect == {"source_key": current.file_key}


@pytest.mark.parametrize(
    "source",
    ["uploads/bob/j/x.pptx", "previews/alice/p/001.png", "../../etc/passwd"],
)
def test_foreign_or_bad_source_is_no_source(source: str) -> None:
    env = Env()
    final = env.edit_version("x", uuid.uuid4(), source)
    assert final.error is not None
    assert final.error.code == "no_source"
    assert env.services.calls == []
