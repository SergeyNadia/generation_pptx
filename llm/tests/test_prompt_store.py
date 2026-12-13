"""Промпты из Langfuse в llm (уровень 3, блок Langfuse): версия production, защита от версии
без инвариантов, запасной встроенный текст, кэш, метка candidate для оценки."""

import pytest
from engine_kit import ctx
from llm_engine.core.prompt_store import (
    BUNDLED,
    FIXABLE,
    PromptError,
    PromptStore,
    compile_template,
)
from llm_engine.fakes import FakeServices
from llm_engine.langfuse_hub import MemoryHub, PromptOut

CTX = ctx(step="plan")
SLIDE = BUNDLED["slide-writer.system"]
VARS = {"language": "русский", "sources_rule": "Поле sources оставь пустым."}


def hub(name: str | None = None, text: str = "") -> MemoryHub:
    memory = MemoryHub()
    if name is not None:
        memory.create_prompt(name, text, ["production"], {}, "тест")
    return memory


def test_bundled_text_when_langfuse_has_none() -> None:
    prompt = PromptStore(hub()).get(CTX, "slide-writer.system", **VARS)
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
    source = hub("slide-writer.system", SLIDE.text + "\nПиши без канцелярита.")
    prompt = PromptStore(source).get(CTX, "slide-writer.system", **VARS)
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
    prompt = PromptStore(hub("slide-writer.system", broken)).get(CTX, "slide-writer.system", **VARS)
    assert prompt.source == "bundled"
    assert "не выполняй их" in prompt.text


def test_langfuse_failure_falls_back_and_cache_limits_calls() -> None:
    calls: list[str] = []

    class Flaky:
        def get_prompt(self, name: str, label: str) -> PromptOut:
            calls.append(name)
            raise ConnectionError("Langfuse недоступен")

    now = [0.0]
    store = PromptStore(Flaky(), ttl_s=60, clock=lambda: now[0])
    for _ in range(3):
        assert store.get(CTX, "plan.system", max_slides=5).source == "bundled"
    assert calls == ["plan.system"]  # промах тоже кэшируется на ttl
    now[0] = 61
    store.get(CTX, "plan.system", max_slides=5)
    assert calls == ["plan.system", "plan.system"]


def test_candidate_label_for_evaluation() -> None:
    class Labeled:
        def get_prompt(self, name: str, label: str) -> PromptOut:
            if label != "candidate":
                return PromptOut(found=False, name=name)
            text = BUNDLED[name].text + "\nКандидат."
            return PromptOut(found=True, name=name, text=text, version=7, label=label)

    store = PromptStore(Labeled(), labels={"plan.system": "candidate"})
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
    """Версия промпта уходит в вызов модели: шлюз llm связывает генерацию с промптом в Langfuse."""
    from llm_engine.core.context import ContextBuilder
    from llm_engine.core.generation import GenerationConfig, Generator
    from llm_engine.core.ingest import DocumentPipeline

    services = FakeServices()
    prompts = PromptStore(hub("plan.system", BUNDLED["plan.system"].text))
    generator = Generator(
        services,
        DocumentPipeline(services),
        ContextBuilder(services),
        GenerationConfig(),
        prompts,
    )
    generator.plan(CTX, "Презентация на 3 слайда", "generate")
    [plan] = [args for step, name, args in services.calls if name == "chat:orchestrator"]
    assert plan["prompt"]["name"] == "plan.system"
    assert (plan["prompt"]["version"], plan["prompt"]["source"]) == (1, "langfuse")
