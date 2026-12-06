"""Трейсы Langfuse: один трейс на run_id, внутри — вызовы моделей (generation) и инструментов.

Ключи Langfuse знает только llm. Без ключей работает NoopTracer. Маскирование выполняет
сам SDK через параметр mask (Langfuse 5.x), поэтому в Langfuse не уходит ничего немаскированного.
Ошибка трейсинга никогда не ломает вызов модели.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol, cast

from llm_service.masking import langfuse_mask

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


@dataclass(frozen=True)
class Score:
    """Оценка запуска (этап 11): метрика, фреймворк и версия рубрики — в имени и комментарии."""

    run_id: str
    name: str
    value: float
    comment: str = ""


class Tracer(Protocol):
    def record(self, event: TraceEvent) -> None: ...
    def score(self, score: Score) -> None: ...
    def dataset(self, name: str, items: list[dict[str, Any]]) -> None: ...
    def flush(self) -> None: ...


class NoopTracer:
    def record(self, event: TraceEvent) -> None:
        return None

    def score(self, score: Score) -> None:
        return None

    def dataset(self, name: str, items: list[dict[str, Any]]) -> None:
        return None

    def flush(self) -> None:
        return None


class MemoryTracer:
    """Для тестов: копит события, применяя то же маскирование, что и Langfuse."""

    def __init__(self) -> None:
        self.events: list[TraceEvent] = []
        self.scores: list[Score] = []
        self.datasets: dict[str, list[dict[str, Any]]] = {}

    def score(self, score: Score) -> None:
        self.scores.append(score)

    def dataset(self, name: str, items: list[dict[str, Any]]) -> None:
        stored = {item["id"]: item for item in self.datasets.get(name, [])}
        stored.update({item["id"]: item for item in items})
        self.datasets[name] = list(stored.values())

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
            metadata = {"run_id": event.run_id, "owner_id": event.owner_id, "step": event.step}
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

    def score(self, score: Score) -> None:
        try:
            self.client.create_score(
                name=score.name,
                value=score.value,
                trace_id=self.client.create_trace_id(seed=score.run_id),
                data_type="NUMERIC",
                comment=score.comment or None,
            )
        except Exception as error:
            log.warning("langfuse score: %s", type(error).__name__)

    def dataset(self, name: str, items: list[dict[str, Any]]) -> None:
        """Датасет кейсов в Langfuse: элементы с постоянным id — повторная загрузка обновляет их."""
        try:
            self.client.create_dataset(name=name)
        except Exception as error:  # уже существует или нет доступа — элементы всё равно пробуем
            log.info("langfuse dataset %s: %s", name, type(error).__name__)
        for item in items:
            self.client.create_dataset_item(
                dataset_name=name,
                id=item["id"],
                input=item.get("input"),
                expected_output=item.get("expected_output"),
                metadata=item.get("metadata"),
            )

    def flush(self) -> None:
        try:
            self.client.flush()
        except Exception as error:
            log.warning("langfuse flush: %s", type(error).__name__)
