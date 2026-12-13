"""Сборка Core Engine из настроек и портов: генератор, граф, Deep Agent, правка, завершение."""

from typing import Any

from llm_engine.core.agent import AgentEngine, ModelFactory
from llm_engine.core.chunking import ChunkingConfig
from llm_engine.core.context import ContextBuilder
from llm_engine.core.edit_service import EditConfig, EditService
from llm_engine.core.finish import Finisher
from llm_engine.core.generation import GenerationConfig, Generator
from llm_engine.core.ingest import DocumentPipeline
from llm_engine.core.prompt_store import PromptStore
from llm_engine.core.quality import QualityConfig
from llm_engine.core.runner import JobRunner, RunnerConfig
from llm_engine.ports import Services
from llm_engine.settings import Settings


def build_runner(
    settings: Settings,
    services: Services,
    prompts: PromptStore,
    checkpointer: Any = None,
    model_factory: ModelFactory | None = None,
) -> JobRunner:
    documents = DocumentPipeline(
        services,
        ChunkingConfig(
            target_min=settings.chunk_target_min,
            target_max=settings.chunk_target_max,
            min_tokens=settings.chunk_min_tokens,
            max_tokens=settings.chunk_max_tokens,
        ),
        QualityConfig(
            min_text_chars=settings.quality_min_text_chars,
            allowed_languages=settings.allowed_language_set,
        ),
    )
    context = ContextBuilder(
        services, budget_tokens=settings.context_budget_tokens, top_k=settings.search_top_k
    )
    generator = Generator(
        services,
        documents,
        context,
        GenerationConfig(max_slides=settings.max_slides, json_retries=settings.json_retries),
        prompts,
    )
    agent = (
        AgentEngine(generator, model_factory, settings.agent_recursion_limit)
        if model_factory is not None
        else None
    )
    editor = EditService(services, EditConfig(settings.json_retries, settings.max_slides), prompts)
    return JobRunner(
        services,
        generator,
        RunnerConfig(
            recursion_limit=settings.recursion_limit_generate,
            recursion_limit_edit=settings.recursion_limit_edit,
            job_timeout_s=float(settings.job_timeout_s),
        ),
        checkpointer=checkpointer,
        agent=agent,
        editor=editor,
        finisher=Finisher(services),
    )
