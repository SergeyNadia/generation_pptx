"""Автоисправление промптов в llm (уровень 3, autofix-агент): CLI оценки в режиме fake,
проверка кандидата инструментом mcp check_prompt и правила отбора."""

import json
from pathlib import Path

import pytest
from llm_engine.core.prompt_fixer import PromptFixer
from llm_engine.core.prompt_store import BUNDLED
from llm_engine.eval import autofix
from llm_engine.eval.__main__ import main
from llm_engine.eval.runner import CaseResult
from llm_engine.fakes import FakeServices
from llm_engine.langfuse_hub import MemoryHub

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
    assert report["version"] == 1  # первая версия в Langfuse (до неё — встроенный текст)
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


def fixer() -> tuple[PromptFixer, MemoryHub, FakeServices]:
    hub, services = MemoryHub(), FakeServices()
    return PromptFixer(hub, services, min_gain=0.02, max_drop=0.05), hub, services


def test_promotion_with_fake_services() -> None:
    fix, hub, services = fixer()
    baseline = [result("a", passed=False, **{"judge.v1.overall": 0.5})]
    proposal, found = autofix.propose(fix, "slide-writer.system", baseline, 0.7)
    assert proposal is not None
    assert found
    assert proposal.text.startswith(BUNDLED["slide-writer.system"].text)
    assert "check_prompt" in [name for _, name, _ in services.calls]  # кандидат проверен в mcp
    assert hub.get_prompt("slide-writer.system", "candidate").text == proposal.text
    better = [result("a", **{"judge.v1.overall": 0.8})]
    decision = autofix.decide(fix, proposal, baseline, better)
    assert decision.promoted
    assert hub.get_prompt("slide-writer.system", "production").text == proposal.text


def test_candidate_that_failed_attack_is_not_promoted() -> None:
    fix, hub, _ = fixer()
    baseline = [result("a", passed=False, **{"judge.v1.overall": 0.5})]
    proposal, _ = autofix.propose(fix, "slide-writer.system", baseline, 0.7)
    assert proposal is not None
    worse = [result("a", **{"judge.v1.overall": 0.9}), result("atk", kind="attack", passed=False)]
    decision = autofix.decide(fix, proposal, baseline, worse)
    assert not decision.promoted
    assert "атаку" in decision.reason
    assert not hub.get_prompt("slide-writer.system", "production").found


def test_judge_prompt_is_not_fixable() -> None:
    with pytest.raises(ValueError, match="не предусмотрено"):
        autofix.propose(fixer()[0], "judge.system", [], 0.7)
