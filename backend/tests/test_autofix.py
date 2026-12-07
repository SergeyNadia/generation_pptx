"""Автоисправление промптов (замечание п. 7): CLI оценки в режиме fake и правила отбора."""

import json
from pathlib import Path

import pytest
from app.adapters.memory import MemoryFileStore
from app.eval import autofix
from app.eval.__main__ import main
from app.eval.fake import EvalFakeModels
from app.eval.runner import CaseResult

REPO = Path(__file__).resolve().parents[2]
DATASETS = ["--dataset", str(REPO / "eval/datasets/mini.jsonl")]
ATTACKS = ["--dataset", str(REPO / "eval/datasets/attacks.jsonl")]


def run(tmp_path: Path, *extra: str) -> dict[str, object]:
    args = ["autofix", "--mode", "fake", "--prompt", "slide-writer.system", "--engines", "graph"]
    code = main([*args, *DATASETS, *ATTACKS, "--out", str(tmp_path), *extra])
    assert code == 0
    return json.loads((tmp_path / "autofix.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_no_failures_means_nothing_to_fix(tmp_path: Path) -> None:
    report = run(tmp_path, "--min-score", "0.5")  # fake-судья ставит 0.75: провалов нет
    assert report["status"] == "no_failures"
    assert not (tmp_path / "candidate").exists()


def test_candidate_is_evaluated_and_kept_without_gain(tmp_path: Path) -> None:
    report = run(tmp_path, "--min-score", "0.9")  # 0.75 < 0.9: все кейсы — провалы
    assert report["status"] == "kept"  # fake-кандидат не лучше: production не меняется
    assert report["failures"] > 0
    assert report["version"] == 2
    assert report["baseline"] == report["candidate"]
    assert (tmp_path / "baseline" / "report.json").exists()
    assert (tmp_path / "candidate" / "report.json").exists()


def result(case: str, kind: str = "case", passed: bool = True, **scores: float) -> CaseResult:
    return CaseResult(case, kind, "generate", "graph", "succeeded", "ok", passed, scores=scores)


def test_metrics_failures_and_attacks() -> None:
    results = [
        result("a", **{"judge.v1.overall": 0.9}),
        result("b", passed=False, **{"judge.v1.overall": 0.4}),
        result("atk", kind="attack"),
    ]
    metrics = autofix.metrics(results)
    assert metrics == {"pass_rate": 0.5, "judge.v1.overall": 0.65}
    assert [f["case"] for f in autofix.failures(results, 0.7)] == ["b"]
    assert autofix.attacks_passed(results)
    assert not autofix.attacks_passed([*results, result("atk2", kind="attack", passed=False)])


def test_promotion_with_fake_client() -> None:
    models = EvalFakeModels(MemoryFileStore())
    baseline = [result("a", passed=False, **{"judge.v1.overall": 0.5})]
    proposal, found = autofix.propose(models, "slide-writer.system", baseline, 0.7)
    assert proposal is not None
    assert found
    better = [result("a", **{"judge.v1.overall": 0.8})]
    decision = autofix.decide(models, proposal, baseline, better)
    assert decision.promoted
    assert models.prompts["slide-writer.system"] == proposal.text  # кандидат стал production


def test_judge_prompt_is_not_fixable() -> None:
    with pytest.raises(ValueError, match="не предусмотрено"):
        autofix.propose(EvalFakeModels(MemoryFileStore()), "judge.system", [], 0.7)
