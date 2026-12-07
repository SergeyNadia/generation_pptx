"""Трейсы Langfuse: один трейс на run_id, внутри — вызовы моделей (generation) и эмбеддингов.

Трейс общий с mcp: id трейса выводится из run_id одинаково (create_trace_id(seed=run_id)),
поэтому вызовы инструментов и поиска (их пишет mcp) и генерации (их пишет llm) лежат в одном
трейсе. Без ключей работает NoopTracer. Маскирование выполняет
сам SDK через параметр mask (Langfuse 5.x), поэтому в Langfuse не уходит ничего немаскированного.
Ошибка трейсинга никогда не ломает вызов модели.
"""

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol, cast

from pptxgen_contracts.masking import langfuse_mask

log = logging.getLogger("pptxgen.llm.tracing")


@dataclass(frozen=True)
class TraceEvent:
    run_id: str
    owner_id: str
    step: str
    name: str
    kind: str  # generation | embedding | tool | retriever
    model: str
    input: Any
    output: Any
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)  # деплоймент, версия промпта


class Tracer(Protocol):
    def record(self, event: TraceEvent) -> None: ...
    def flush(self) -> None: ...


class NoopTracer:
    def record(self, event: TraceEvent) -> None:
        return None

    def flush(self) -> None:
        return None


class MemoryTracer:
    """Для тестов: копит события, применяя то же маскирование, что и Langfuse."""

    def __init__(self) -> None:
        self.events: list[TraceEvent] = []

    def record(self, event: TraceEvent) -> None:
        self.events.append(
            TraceEvent(
                **{
                    **event.__dict__,
                    "input": langfuse_mask(data=event.input),
                    "output": langfuse_mask(data=event.output),
                }
            )
        )

    def flush(self) -> None:
        return None


class LangfuseTracer:
    def __init__(self, public_key: str, secret_key: str, host: str, **client_options: Any) -> None:
        from langfuse import Langfuse

        self.client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=host,
            mask=langfuse_mask,
            **client_options,
        )

    def record(self, event: TraceEvent) -> None:
        from langfuse.types import TraceContext

        try:
            context = TraceContext(trace_id=self.client.create_trace_id(seed=event.run_id))
            metadata = {
                **event.metadata,
                "run_id": event.run_id,
                "owner_id": event.owner_id,
                "step": event.step,
            }
            level: Literal["ERROR", "DEFAULT"] = "ERROR" if event.error else "DEFAULT"
            if event.kind in ("generation", "embedding"):
                # as_type — Literal в перегрузках SDK; у generation и embedding одинаковые поля
                observation: Any = self.client.start_observation(
                    trace_context=context,
                    name=event.name,
                    as_type=cast(Any, event.kind),
                    input=event.input,
                    output=event.output,
                    model=event.model or None,
                    metadata=metadata,
                    usage_details={"input": event.tokens_in, "output": event.tokens_out},
                    cost_details={"total": float(event.cost_usd)},
                    level=level,
                    status_message=event.error,
                )
            else:
                observation = self.client.start_observation(
                    trace_context=context,
                    name=event.name,
                    as_type="retriever" if event.kind == "retriever" else "tool",
                    input=event.input,
                    output=event.output,
                    metadata=metadata,
                    level=level,
                    status_message=event.error,
                )
            observation.end()
        except Exception as error:  # трейсинг не должен ломать вызов
            log.warning("langfuse: %s", type(error).__name__)

    def flush(self) -> None:
        try:
            self.client.flush()
        except Exception as error:
            log.warning("langfuse flush: %s", type(error).__name__)
