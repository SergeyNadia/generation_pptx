"""Воркер RAGAS и DeepEval: запускается интерпретатором отдельного venv (EVAL_PYTHON).

Самостоятельный скрипт (без импорта app): deepeval требует click<8.4 и не ставится в общий
venv backend. Вход — JSON в stdin: {"samples": [...], "endpoint": {"base_url", "headers"}};
JWT для mcp (право eval, до 5 минут) — в переменной окружения EVAL_LLM_TOKEN
(не в argv и не в stdin-логах).
Выход — JSON в stdout: {"scores": {...}, "errors": [...]}.
Модель-судья для обоих фреймворков — роль judge через OpenAI-совместимый шлюз mcp.

API проверены на ragas 0.4.4 и deepeval 4.3.7.
"""

import json
import os
import re
import sys
from typing import Any


def _json_of(text: str) -> str:
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return fenced.group(1) if fenced else text


def _chat(endpoint: dict[str, Any]) -> Any:
    from langchain_openai import ChatOpenAI
    from pydantic import SecretStr

    return ChatOpenAI(
        model="judge",
        base_url=endpoint["base_url"],
        api_key=SecretStr(os.environ["EVAL_LLM_TOKEN"]),
        use_responses_api=False,
        max_retries=0,
        timeout=120,
        temperature=0,
        default_headers=endpoint.get("headers", {}),
    )


def ragas_scores(samples: list[dict[str, Any]], endpoint: dict[str, Any]) -> dict[str, float]:
    from ragas import EvaluationDataset, evaluate
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import Faithfulness, LLMContextPrecisionWithReference, LLMContextRecall

    dataset = EvaluationDataset.from_list(
        [
            {
                "user_input": s["question"],
                "response": s["answer"],
                "retrieved_contexts": s["contexts"],
                "reference": s["reference"],
            }
            for s in samples
        ]
    )
    result = evaluate(
        dataset,
        metrics=[Faithfulness(), LLMContextPrecisionWithReference(), LLMContextRecall()],
        llm=LangchainLLMWrapper(_chat(endpoint)),
        show_progress=False,
    )
    frame = result.to_pandas()
    names = {
        "faithfulness": "ragas.faithfulness",
        "llm_context_precision_with_reference": "ragas.context_precision",
        "context_recall": "ragas.context_recall",
    }
    return {
        target: float(frame[column].mean())
        for column, target in names.items()
        if column in frame and frame[column].notna().any()
    }


def deepeval_scores(samples: list[dict[str, Any]], endpoint: dict[str, Any]) -> dict[str, float]:
    from deepeval.metrics import (
        AnswerRelevancyMetric,
        ContextualPrecisionMetric,
        ContextualRecallMetric,
        FaithfulnessMetric,
    )
    from deepeval.models import DeepEvalBaseLLM
    from deepeval.test_case import LLMTestCase

    model = _chat(endpoint)

    class JudgeModel(DeepEvalBaseLLM):  # type: ignore[misc]
        def load_model(self, *args: Any, **kwargs: Any) -> Any:
            return model

        def generate(self, prompt: str, schema: Any = None, **kwargs: Any) -> Any:
            text = str(model.invoke(prompt).content)
            return schema.model_validate_json(_json_of(text)) if schema else text

        async def a_generate(self, prompt: str, schema: Any = None, **kwargs: Any) -> Any:
            text = str((await model.ainvoke(prompt)).content)
            return schema.model_validate_json(_json_of(text)) if schema else text

        def get_model_name(self, *args: Any, **kwargs: Any) -> str:
            return "pptxgen-judge"

    judge = JudgeModel()
    metrics = {
        "deepeval.faithfulness": FaithfulnessMetric,
        "deepeval.contextual_precision": ContextualPrecisionMetric,
        "deepeval.contextual_recall": ContextualRecallMetric,
        "deepeval.answer_relevancy": AnswerRelevancyMetric,
    }
    totals: dict[str, list[float]] = {name: [] for name in metrics}
    for sample in samples:
        case = LLMTestCase(
            input=sample["question"],
            actual_output=sample["answer"],
            retrieval_context=sample["contexts"],
            expected_output=sample["reference"],
        )
        for name, metric_class in metrics.items():
            metric = metric_class(model=judge, async_mode=False, include_reason=False)
            metric.measure(case)
            if metric.score is not None:
                totals[name].append(float(metric.score))
    return {name: sum(v) / len(v) for name, v in totals.items() if v}


def main() -> int:
    # backend без интернета: телеметрия фреймворков отключена до их импорта
    os.environ["RAGAS_DO_NOT_TRACK"] = "true"
    os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"
    os.environ["DEEPEVAL_UPDATE_WARNING_OPT_IN"] = "NO"
    request = json.load(sys.stdin)
    scores: dict[str, float] = {}
    errors: list[str] = []
    for name, func in (("ragas", ragas_scores), ("deepeval", deepeval_scores)):
        try:
            measured = func(request["samples"], request["endpoint"])
            if not measured:
                errors.append(f"{name}: нет оценок (ошибки вызовов модели-судьи)")
            scores.update(measured)
        except Exception as error:  # отчёт о фреймворке, а не падение всего прогона
            errors.append(f"{name}: {type(error).__name__}: {str(error)[:200]}")
    json.dump({"scores": scores, "errors": errors}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
