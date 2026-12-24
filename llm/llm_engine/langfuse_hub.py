"""Langfuse в llm (карта уровня 1: Langfuse подключён к llm): трейсы, промпты, датасеты, оценки
и метрики.

- Промпты: версии и метки (production, candidate) хранятся в Langfuse. llm берёт текст с меткой
  production (кэш процесса на PROMPT_CACHE_TTL_S); если промпта в Langfuse нет, берётся
  встроенный текст из кода (он же становится версией 1 при `prompts push`).
- Датасеты кейсов и атак — Langfuse Datasets (push_dataset, get_dataset).
- Оценки запусков и метрики версий промптов — Langfuse Scores; метрики версии промпта —
  оценки `prompt_eval.<метрика>` с metadata {prompt, version}, их читает prompt_metrics.
- Вызовы инструментов mcp и Retriever пишутся в трейс запуска (id трейса из run_id — тот же,
  что у генераций).

Без ключей Langfuse работает MemoryHub: промпты и оценки живут в памяти процесса.
"""

import logging
import statistics
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pydantic import BaseModel, Field

log = logging.getLogger("pptxgen.llm.langfuse")


class PromptOut(BaseModel):
    """Промпт из Langfuse (метка production или указанная) или признак «нет такого»."""

    found: bool
    name: str
    text: str = ""
    version: int | None = None
    label: str = ""
    config: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class ToolEvent:
    run_id: str
    owner_id: str
    step: str
    name: str
    kind: str  # tool | retriever
    input: Any
    output: Any
    error: str | None = None


class Hub(Protocol):
    def get_prompt(self, name: str, label: str) -> PromptOut: ...
    def create_prompt(
        self, name: str, text: str, labels: list[str], config: dict[str, Any], message: str
    ) -> int | None: ...
    def set_labels(self, name: str, version: int, labels: list[str]) -> None: ...
    def push_scores(
        self, run_id: str, scores: list[dict[str, Any]], metadata: dict[str, Any]
    ) -> int: ...
    def push_dataset(self, name: str, items: list[dict[str, Any]]) -> int: ...
    def get_dataset(self, name: str) -> list[dict[str, Any]]: ...
    def record_prompt_eval(
        self, name: str, version: int | None, metrics: dict[str, float], label: str
    ) -> None: ...
    def prompt_metrics(self, name: str) -> list[dict[str, Any]]: ...
    def record(self, event: ToolEvent) -> None: ...
    def flush(self) -> None: ...


@dataclass
class _Prompt:
    version: int
    text: str
    labels: set[str]
    config: dict[str, Any]


@dataclass
class MemoryHub:
    """Langfuse в памяти: тесты и запуск без ключей (поведение меток — как в Langfuse)."""

    prompts: dict[str, list[_Prompt]] = field(default_factory=dict)
    scores: list[dict[str, Any]] = field(default_factory=list)
    datasets: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    evals: list[dict[str, Any]] = field(default_factory=list)
    events: list[ToolEvent] = field(default_factory=list)

    def get_prompt(self, name: str, label: str) -> PromptOut:
        for prompt in reversed(self.prompts.get(name, [])):
            if label in prompt.labels:
                return PromptOut(
                    found=True,
                    name=name,
                    text=prompt.text,
                    version=prompt.version,
                    label=label,
                    config=prompt.config,
                )
        return PromptOut(found=False, name=name)

    def create_prompt(
        self, name: str, text: str, labels: list[str], config: dict[str, Any], message: str
    ) -> int:
        versions = self.prompts.setdefault(name, [])
        for prompt in versions:  # метка у промпта одна: новая версия забирает её у старой
            prompt.labels -= set(labels)
        versions.append(_Prompt(len(versions) + 1, text, set(labels) | {"latest"}, config))
        for prompt in versions[:-1]:
            prompt.labels.discard("latest")
        return len(versions)

    def set_labels(self, name: str, version: int, labels: list[str]) -> None:
        for prompt in self.prompts.get(name, []):
            if prompt.version == version:
                prompt.labels |= set(labels)
            else:
                prompt.labels -= set(labels)

    def push_scores(
        self, run_id: str, scores: list[dict[str, Any]], metadata: dict[str, Any]
    ) -> int:
        self.scores += [{**s, "run_id": run_id, "metadata": metadata} for s in scores]
        return len(scores)

    def push_dataset(self, name: str, items: list[dict[str, Any]]) -> int:
        stored = self.datasets.setdefault(name, {})
        stored.update({item["id"]: item for item in items})
        return len(items)

    def get_dataset(self, name: str) -> list[dict[str, Any]]:
        return list(self.datasets.get(name, {}).values())

    def record_prompt_eval(
        self, name: str, version: int | None, metrics: dict[str, float], label: str
    ) -> None:
        self.evals.append({"prompt": name, "version": version, "label": label, **metrics})

    def prompt_metrics(self, name: str) -> list[dict[str, Any]]:
        return _aggregate([e for e in self.evals if e["prompt"] == name])

    def record(self, event: ToolEvent) -> None:
        self.events.append(event)

    def flush(self) -> None:
        return None


class LangfuseHub:
    """Langfuse cloud через SDK 5.x. Сбой трейса не ломает вызов."""

    def __init__(
        self,
        public_key: str,
        secret_key: str,
        host: str,
        prompt_ttl_s: int = 60,
        **client_options: Any,
    ) -> None:
        from langfuse import Langfuse
        from pptxgen_contracts.masking import langfuse_mask

        self.client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=host,
            mask=langfuse_mask,
            **client_options,
        )
        self.prompt_ttl_s = prompt_ttl_s
        self._cache: dict[str, tuple[float, PromptOut]] = {}
        self._lock = threading.Lock()

    def get_prompt(self, name: str, label: str) -> PromptOut:
        key = f"{name}:{label}"
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        try:
            prompt = self.client.get_prompt(name, label=label, type="text", cache_ttl_seconds=0)
            result = PromptOut(
                found=True,
                name=name,
                text=str(prompt.prompt),
                version=int(prompt.version),
                label=label,
                config=dict(prompt.config or {}),
            )
        except Exception as error:  # нет промпта или Langfuse недоступен — встроенный текст
            log.info("langfuse prompt %s/%s: %s", name, label, type(error).__name__)
            result = PromptOut(found=False, name=name)
        with self._lock:
            self._cache[key] = (time.monotonic() + self.prompt_ttl_s, result)
        return result

    def _forget(self, name: str, labels: list[str]) -> None:
        with self._lock:
            for label in labels:
                self._cache.pop(f"{name}:{label}", None)

    def create_prompt(
        self, name: str, text: str, labels: list[str], config: dict[str, Any], message: str
    ) -> int | None:
        prompt = self.client.create_prompt(
            name=name,
            prompt=text,
            labels=labels,
            type="text",
            config=config,
            commit_message=message[:500] or None,
        )
        self._forget(name, labels)
        return int(prompt.version)

    def set_labels(self, name: str, version: int, labels: list[str]) -> None:
        self.client.update_prompt(name=name, version=version, new_labels=labels)
        self._forget(name, labels)

    def push_scores(
        self, run_id: str, scores: list[dict[str, Any]], metadata: dict[str, Any]
    ) -> int:
        def send() -> None:
            trace_id = self.client.create_trace_id(seed=run_id)
            for score in scores:
                self.client.create_score(
                    name=score["name"],
                    value=float(score["value"]),
                    trace_id=trace_id,
                    data_type="NUMERIC",
                    comment=score.get("comment") or None,
                    metadata=metadata or None,
                )
            self.client.flush()

        send()
        return len(scores)

    def push_dataset(self, name: str, items: list[dict[str, Any]]) -> int:
        def send() -> None:
            try:
                self.client.create_dataset(name=name)
            except Exception as error:  # уже существует — элементы всё равно обновляем
                log.info("langfuse dataset %s: %s", name, type(error).__name__)
            for item in items:
                self.client.create_dataset_item(
                    dataset_name=name,
                    id=item["id"],
                    input=item.get("input"),
                    expected_output=item.get("expected_output"),
                    metadata=item.get("metadata"),
                )
            self.client.flush()

        try:
            send()
        except Exception as error:  # отказ Langfuse не должен срывать прогон оценки
            status = getattr(error, "status_code", None)
            log.warning(
                "langfuse dataset %s не загружен: %s %s", name, type(error).__name__, status
            )
            return 0
        return len(items)

    def get_dataset(self, name: str) -> list[dict[str, Any]]:
        def load() -> list[dict[str, Any]]:
            dataset = self.client.get_dataset(name)
            return [
                {
                    "id": item.id,
                    "input": item.input,
                    "expected_output": item.expected_output,
                    "metadata": item.metadata,
                }
                for item in dataset.items
            ]

        return load()

    def record_prompt_eval(
        self, name: str, version: int | None, metrics: dict[str, float], label: str
    ) -> None:
        scores = [
            {"name": f"prompt_eval.{metric}", "value": max(0.0, min(1.0, float(value)))}
            for metric, value in metrics.items()
        ]
        metadata = {"prompt": name, "version": version, "label": label}
        self.push_scores(f"prompt-eval:{name}:{version}:{label}", scores, metadata)

    def prompt_metrics(self, name: str) -> list[dict[str, Any]]:
        """Метрики версий промпта из оценок prompt_eval.* за 90 дней. [Проверить] формат
        ответа scores.get_many на вашей версии Langfuse: поля value и metadata."""

        def load() -> list[dict[str, Any]]:
            since = datetime.now(UTC) - timedelta(days=90)
            rows: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(20):
                page = self.client.api.scores.get_many(
                    limit=100, cursor=cursor, from_timestamp=since
                )
                for score in getattr(page, "data", []) or []:
                    score_name = str(getattr(score, "name", ""))
                    metadata = getattr(score, "metadata", None) or {}
                    if not score_name.startswith("prompt_eval.") or metadata.get("prompt") != name:
                        continue
                    rows.append(
                        {
                            "prompt": name,
                            "version": metadata.get("version"),
                            "label": metadata.get("label", ""),
                            score_name.removeprefix("prompt_eval."): getattr(score, "value", 0),
                        }
                    )
                meta = getattr(page, "meta", None)
                cursor = getattr(meta, "next_cursor", None) if meta is not None else None
                if not cursor:
                    break
            return rows

        return _aggregate(load())

    def record(self, event: ToolEvent) -> None:
        from langfuse.types import TraceContext

        try:
            context = TraceContext(trace_id=self.client.create_trace_id(seed=event.run_id))
            observation = self.client.start_observation(
                trace_context=context,
                name=event.name,
                as_type="retriever" if event.kind == "retriever" else "tool",
                input=event.input,
                output=event.output,
                metadata={"run_id": event.run_id, "owner_id": event.owner_id, "step": event.step},
                level="ERROR" if event.error else "DEFAULT",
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


def _aggregate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Средние метрики по (версия, метка)."""
    groups: dict[tuple[Any, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        group = groups[(row.get("version"), str(row.get("label", "")))]
        for key, value in row.items():
            if key not in ("prompt", "version", "label") and isinstance(value, int | float):
                group[key].append(float(value))
    return [
        {
            "version": version,
            "label": label,
            "metrics": {k: round(statistics.fmean(v), 4) for k, v in sorted(values.items())},
        }
        for (version, label), values in sorted(groups.items(), key=lambda g: str(g[0]))
    ]
