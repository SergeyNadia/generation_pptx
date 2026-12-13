"""RAGAS и DeepEval (сценарий 3): метрики привязки слайдов к документам (раздел 5.4).

Фреймворки работают в отдельном venv (`EVAL_PYTHON`, по умолчанию /opt/evalvenv) через
воркер `frameworks_worker.py`: deepeval несовместим по зависимостям с общим lock.
Модель-судья у обоих — роль `judge` через OpenAI-совместимый вход сервиса models (JWT llm):
llm по-прежнему без ключей провайдера.
"""

import json
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

WORKER = Path(__file__).with_name("frameworks_worker.py")
DEFAULT_PYTHON = "/opt/evalvenv/bin/python"


@dataclass(frozen=True)
class RagSample:
    """Один слайд сценария 3: вопрос (запрос + заголовок), ответ (текст), контексты, эталон."""

    question: str
    answer: str
    contexts: list[str]
    reference: str


@dataclass(frozen=True)
class JudgeEndpoint:
    base_url: str  # …/v1 сервиса models (OpenAI-совместимый)
    token: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FrameworkResult:
    scores: dict[str, float]
    errors: list[str]


# пары метрик, которые сверяются между фреймворками
RECONCILE = {
    "faithfulness": ("ragas.faithfulness", "deepeval.faithfulness"),
    "context_precision": ("ragas.context_precision", "deepeval.contextual_precision"),
    "context_recall": ("ragas.context_recall", "deepeval.contextual_recall"),
}


def eval_python() -> str:
    return os.environ.get("EVAL_PYTHON", DEFAULT_PYTHON)


def available(python: str | None = None) -> bool:
    return Path(python or eval_python()).is_file()


def run(
    samples: list[RagSample],
    endpoint: JudgeEndpoint,
    python: str | None = None,
    timeout_s: float = 1800,
) -> FrameworkResult:
    request = {
        "samples": [asdict(s) for s in samples],
        "endpoint": {"base_url": endpoint.base_url, "headers": endpoint.headers},
    }
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG", "TMPDIR"}}
    env["EVAL_LLM_TOKEN"] = endpoint.token
    completed = subprocess.run(  # noqa: S603 — свой скрипт и свой интерпретатор
        [python or eval_python(), "-I", str(WORKER)],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=env,
        check=False,
    )
    if completed.returncode != 0:
        tail = completed.stderr.strip().splitlines()[-1:] or ["нет вывода"]
        return FrameworkResult({}, [f"воркер: код {completed.returncode}: {tail[0][:200]}"])
    data = json.loads(completed.stdout)
    return FrameworkResult({k: float(v) for k, v in data["scores"].items()}, data["errors"])


def reconcile(scores: dict[str, float], threshold: float) -> list[str]:
    """Расхождение фреймворков выше порога — кейс на ручной разбор (раздел 5.4)."""
    flags = []
    for metric, (left, right) in RECONCILE.items():
        if left in scores and right in scores and abs(scores[left] - scores[right]) > threshold:
            flags.append(f"{metric}: ragas {scores[left]:.2f} vs deepeval {scores[right]:.2f}")
    return flags
