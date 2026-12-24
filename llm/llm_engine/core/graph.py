"""Core Engine в llm, режим baseline: детерминированный граф LangGraph (схема 3.3 A).

    START → [ingest, только сценарий 3] → plan → slide ⟲ (по одному слайду за шаг) →
    build (mcp build_pptx) → END

Состояние — простые данные (план, слайды, источники, ключи картинок), поэтому чекпоинт
(PostgresSaver, база checkpoints, напрямую из llm) переживает перезапуск: задача продолжается
со слайда, на котором остановилась. 20 слайдов — 23 шага при recursion_limit 60. Таймаут
задачи проверяется перед каждым узлом.
"""

import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from pptxgen_contracts.engine_api import JobDocument

from llm_engine.core.events import JobEvents
from llm_engine.core.generation import Generator, used_image_keys
from llm_engine.ports import RunContext


class JobTimeoutError(Exception):
    code = "timeout"


class GenerationState(TypedDict):
    job_id: str
    owner_id: str
    run_id: str
    budget_usd: str
    scenario: str  # generate | from_docs
    request: str
    presentation_id: str  # куда писать версию: id выдаёт backend
    version_id: str
    documents: list[dict[str, Any]]  # JobDocument сценария 3
    plan: NotRequired[dict[str, Any]]
    slides: NotRequired[list[dict[str, Any]]]
    version: NotRequired[dict[str, Any]]
    ingest: NotRequired[list[dict[str, Any]]]


def context_of(state: GenerationState, step: str) -> RunContext:
    return RunContext(
        state["owner_id"],
        uuid.UUID(state["run_id"]),
        uuid.UUID(state["job_id"]),
        Decimal(state["budget_usd"]),
        step=step,
    )


def build_graph(
    generator: Generator,
    deadline: float,
    checkpointer: Any = None,
    events: JobEvents | None = None,
) -> Any:
    events = events or JobEvents()

    def guarded(node: Callable[[GenerationState], dict[str, Any]]) -> Callable[..., Any]:
        def run(state: GenerationState) -> dict[str, Any]:
            if time.monotonic() >= deadline:  # >=: часы Windows идут шагом ~15 мс
                raise JobTimeoutError("превышено время выполнения задачи")
            if node.__name__ == "slide":
                events.stage(f"slide:{len(state.get('slides', [])) + 1}")
            else:
                events.stage(node.__name__)
            return node(state)

        run.__name__ = node.__name__
        return run

    def ingest(state: GenerationState) -> dict[str, Any]:
        documents = [JobDocument.model_validate(d) for d in state["documents"]]
        report = generator.ingest(context_of(state, "ingest"), documents, events.document)
        return {
            "ingest": [
                {"document_id": str(o.document_id), "status": o.status, "reason": o.reason}
                for o in report.outcomes
            ]
        }

    def plan(state: GenerationState) -> dict[str, Any]:
        ctx = context_of(state, "plan")
        data = generator.plan(ctx, state["request"], state["scenario"])
        return {"plan": data, "slides": []}

    def slide(state: GenerationState) -> dict[str, Any]:
        slides = list(state.get("slides", []))
        ctx = context_of(state, "slide")
        item = generator.slide(
            ctx,
            state["plan"],
            len(slides),
            state["request"],
            state["scenario"],
            used_image_keys(slides),
        )
        return {"slides": [*slides, item]}

    def build(state: GenerationState) -> dict[str, Any]:
        # байты .pptx в состоянии не храним: файл версии пишет mcp, в чекпоинт идёт только итог
        version = generator.finalize(
            context_of(state, "build"),
            state["plan"],
            state["slides"],
            uuid.UUID(state["presentation_id"]),
            uuid.UUID(state["version_id"]),
        )
        return {"version": version}

    def after_start(state: GenerationState) -> str:
        return "ingest" if state["scenario"] == "from_docs" else "plan"

    def after_slide(state: GenerationState) -> str:
        done = len(state.get("slides", []))
        return "slide" if done < len(state["plan"]["slides"]) else "build"

    graph = StateGraph(GenerationState)
    graph.add_node("ingest", guarded(ingest))
    graph.add_node("plan", guarded(plan))
    graph.add_node("slide", guarded(slide))
    graph.add_node("build", guarded(build))
    graph.add_conditional_edges(START, after_start, ["ingest", "plan"])
    graph.add_edge("ingest", "plan")
    graph.add_edge("plan", "slide")
    graph.add_conditional_edges("slide", after_slide, ["slide", "build"])
    graph.add_edge("build", END)
    return graph.compile(checkpointer=checkpointer, name="generation")
