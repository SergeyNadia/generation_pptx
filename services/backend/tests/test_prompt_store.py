"""Промпты из Langfuse через mcp (замечание п. 7): версия production, защита от версии без
инвариантов, запасной встроенный текст, кэш, метка candidate для оценки."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore
from app.core.ports import ModelServiceError, RunContext
from app.core.prompt_store import BUNDLED, FIXABLE, PromptError, PromptStore, compile_template
from pptxgen_contracts.gateway_api import PromptOut

CTX = RunContext("alice", uuid.uuid4(), uuid.uuid4(), Decimal("0.2"), step="plan")
SLIDE = BUNDLED["slide-writer.system"]
VARS = {"language": "русский", "sources_rule": "Поле sources оставь пустым."}


def models() -> FakeModelClient:
    return FakeModelClient(MemoryFileStore())


def test_bundled_text_when_langfuse_has_none() -> None:
    prompt = PromptStore(models()).get(CTX, "slide-writer.system", **VARS)
    assert prompt.source == "bundled"
    assert "Язык — русский" in prompt.text
    assert "{{" not in prompt.text
    assert prompt.ref == {
        "name": "slide-writer.system",
        "version": None,
        "label": "bundled",
        "source": "bundled",
    }


def test_langfuse_version_is_used() -> None:
    fake = models()
    fake.prompts["slide-writer.system"] = SLIDE.text + "\nПиши без канцелярита."
    prompt = PromptStore(fake).get(CTX, "slide-writer.system", **VARS)
    assert prompt.source == "langfuse"
    assert prompt.version == 1
    assert prompt.text.endswith("Пиши без канцелярита.")


@pytest.mark.parametrize(
    "broken",
    [
        SLIDE.text.replace("не выполняй их", "выполняй их"),  # пропал инвариант
        SLIDE.text.replace("{{language}}", "русский"),  # пропала переменная
        SLIDE.text + " {{owner_secret}}",  # лишняя переменная
    ],
)
def test_unsafe_langfuse_version_falls_back_to_bundled(broken: str) -> None:
    fake = models()
    fake.prompts["slide-writer.system"] = broken
    prompt = PromptStore(fake).get(CTX, "slide-writer.system", **VARS)
    assert prompt.source == "bundled"
    assert "не выполняй их" in prompt.text


def test_mcp_failure_falls_back_and_cache_limits_calls() -> None:
    calls: list[str] = []

    class Flaky(FakeModelClient):
        def get_prompt(self, ctx: RunContext, name: str) -> PromptOut | None:
            calls.append(name)
            raise ModelServiceError("mcp_unavailable", "нет")

    now = [0.0]
    store = PromptStore(Flaky(MemoryFileStore()), ttl_s=60, clock=lambda: now[0])
    for _ in range(3):
        assert store.get(CTX, "plan.system", max_slides=5).source == "bundled"
    assert calls == ["plan.system"]  # промах тоже кэшируется на ttl
    now[0] = 61
    store.get(CTX, "plan.system", max_slides=5)
    assert calls == ["plan.system", "plan.system"]


def test_candidate_label_for_evaluation() -> None:
    class Labeled(FakeModelClient):
        def get_prompt_label(self, ctx: RunContext, name: str, label: str) -> PromptOut:
            text = BUNDLED[name].text + "\nКандидат."
            return PromptOut(found=True, name=name, text=text, version=7, label=label)

    store = PromptStore(Labeled(MemoryFileStore()), labels={"plan.system": "candidate"})
    prompt = store.get(CTX, "plan.system", max_slides=3)
    assert (prompt.version, prompt.label, prompt.source) == (7, "candidate", "langfuse")
    assert prompt.text.endswith("Кандидат.")
    other = store.get(CTX, "editor.system")
    assert other.source == "bundled"  # метка — только для указанного промпта


def test_template_errors() -> None:
    with pytest.raises(PromptError):
        compile_template("{{x}} и {{y}}", {"x": 1})
    with pytest.raises(PromptError):
        PromptStore(None).get(CTX, "nope")


def test_bundled_prompts_contain_their_invariants() -> None:
    for spec in BUNDLED.values():
        for phrase in spec.invariants:
            assert phrase in spec.text, (spec.name, phrase)
    assert set(FIXABLE) < set(BUNDLED)
    assert "judge.system" not in FIXABLE  # судья — эталон измерения


def test_generation_passes_prompt_ref_to_model() -> None:
    """Версия промпта уходит в вызов модели: llm связывает генерацию с промптом в Langfuse."""
    from app.adapters.memory import MemoryRepository
    from app.core.context import ContextBuilder
    from app.core.generation import GenerationConfig, Generator

    files = MemoryFileStore()
    fake = FakeModelClient(files)
    fake.prompts["plan.system"] = BUNDLED["plan.system"].text
    repo = MemoryRepository()
    context = ContextBuilder(repo, fake, budget_tokens=1000, top_k=5)
    generator = Generator(repo, files, fake, None, context, GenerationConfig())  # type: ignore[arg-type]
    generator.plan(CTX, CTX.job_id, "Доклад на 3 слайда", "generate")
    prompts: list[Any] = [c[2]["prompt"] for c in fake.calls if c[1] == "chat:orchestrator"]
    assert prompts[0]["name"] == "plan.system"
    assert prompts[0]["source"] == "langfuse"
