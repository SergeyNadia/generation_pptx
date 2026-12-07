"""Core Engine, режим baseline: детерминированный граф LangGraph (разделы 4.4, 5.3).

    START → [ingest, только сценарий 3] → plan → slide ⟲ (по одному слайду за шаг) →
    assemble → save → END

Состояние — простые данные (план, слайды, источники, ключи картинок), поэтому чекпоинт
(PostgresSaver, база checkpoints) переживает перезапуск: задача продолжается со слайда,
на котором остановилась. 20 слайдов — 24 шага при recursion_limit 60. Таймаут задачи
проверяется перед каждым узлом.
"""

import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from app.core.generation import Generator
from app.core.ports import RunContext


class JobTimeoutError(Exception):
    code = "timeout"


class GenerationState(TypedDict):
    job_id: str
    owner_id: str
    run_id: str
    budget_usd: str
    scenario: str  # generate | from_docs
    request: str
    plan: NotRequired[dict[str, Any]]
    slides: NotRequired[list[dict[str, Any]]]
    version_id: NotRequired[str]
    presentation_id: NotRequired[str]
    warnings: NotRequired[list[str]]
    ingest: NotRequired[list[dict[str, Any]]]


def context_of(state: GenerationState, step: str) -> RunContext:
    return RunContext(
        state["owner_id"],
        uuid.UUID(state["run_id"]),
        uuid.UUID(state["job_id"]),
        Decimal(state["budget_usd"]),
        step=step,
    )


def build_graph(generator: Generator, deadline: float, checkpointer: Any = None) -> Any:
    def guarded(node: Callable[[GenerationState], dict[str, Any]]) -> Callable[..., Any]:
        def run(state: GenerationState) -> dict[str, Any]:
            if time.monotonic() > deadline:
                raise JobTimeoutError("превышено время выполнения задачи")
            return node(state)

        run.__name__ = node.__name__
        return run

    def ingest(state: GenerationState) -> dict[str, Any]:
        report = generator.ingest(context_of(state, "ingest"), uuid.UUID(state["job_id"]))
        return {
            "ingest": [
                {"document_id": str(o.document_id), "status": o.status, "reason": o.reason}
                for o in report.outcomes
            ]
        }

    def plan(state: GenerationState) -> dict[str, Any]:
        ctx = context_of(state, "plan")
        data = generator.plan(ctx, ctx.job_id, state["request"], state["scenario"])
        return {"plan": data, "slides": []}

    def slide(state: GenerationState) -> dict[str, Any]:
        slides = list(state.get("slides", []))
        ctx = context_of(state, "slide")
        item = generator.slide(
            ctx, ctx.job_id, state["plan"], len(slides), state["request"], state["scenario"]
        )
        return {"slides": [*slides, item]}

    def assemble(state: GenerationState) -> dict[str, Any]:
        # сборка дешёвая и детерминированная: файл собирается заново в save, в чекпоинт
        # кладутся только предупреждения (байты .pptx в состоянии не храним)
        result = generator.assemble(state["plan"], state["slides"], state["owner_id"])
        return {"warnings": result.warnings}

    def save(state: GenerationState) -> dict[str, Any]:
        ctx = context_of(state, "save")
        version = generator.finalize(ctx, ctx.job_id, state["plan"], state["slides"])
        return {"version_id": str(version.id), "presentation_id": str(version.presentation_id)}

    def after_start(state: GenerationState) -> str:
        return "ingest" if state["scenario"] == "from_docs" else "plan"

    def after_slide(state: GenerationState) -> str:
        done = len(state.get("slides", []))
        return "slide" if done < len(state["plan"]["slides"]) else "assemble"

    graph = StateGraph(GenerationState)
    graph.add_node("ingest", guarded(ingest))
    graph.add_node("plan", guarded(plan))
    graph.add_node("slide", guarded(slide))
    graph.add_node("assemble", guarded(assemble))
    graph.add_node("save", guarded(save))
    graph.add_conditional_edges(START, after_start, ["ingest", "plan"])
    graph.add_edge("ingest", "plan")
    graph.add_edge("plan", "slide")
    graph.add_conditional_edges("slide", after_slide, ["slide", "assemble"])
    graph.add_edge("assemble", "save")
    graph.add_edge("save", END)
    return graph.compile(checkpointer=checkpointer, name="generation")
