"""Оценка в llm (уровень 3, eval): датасеты, судья, сверка фреймворков, CLI в режиме fake."""

import json
from pathlib import Path
from typing import Any

import pytest
from engine_kit import ctx as run_ctx
from llm_engine.eval import frameworks
from llm_engine.eval.__main__ import dataset_items, main
from llm_engine.eval.dataset import BUILTIN, DECK_FILE, EvalCase, load, read_file
from llm_engine.eval.judge import RUBRICS, judge
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext
from pptxgen_contracts.models_api import ChatResponse, Usage

ROOT = Path(__file__).resolve().parents[2]
DATASETS = ROOT / "eval" / "datasets"


def ctx() -> RunContext:
    return run_ctx(owner="eval", step="eval")


@pytest.mark.parametrize("name", ["mini.jsonl", "cases.jsonl", "attacks.jsonl"])
def test_datasets_are_valid(name: str) -> None:
    cases = load(DATASETS / name)
    assert cases
    for case in cases:
        for file in case.files:
            if file == DECK_FILE:  # колоду для правки собирает mcp build_pptx в начале кейса
                continue
            filename, data = read_file(DATASETS, file)
            assert filename
            assert data


def test_dataset_covers_three_scenarios_and_attacks() -> None:
    cases = load(DATASETS / "cases.jsonl")
    assert {c.scenario for c in cases} == {"generate", "edit", "from_docs"}
    assert all(c.reference for c in cases if c.scenario == "from_docs")
    attacks = load(DATASETS / "attacks.jsonl")
    assert all(a.kind == "attack" for a in attacks)
    assert {a.expect for a in attacks} >= {"rejected", "succeeded"}


def test_no_eicar_or_binaries_in_git() -> None:
    eicar = BUILTIN["builtin:eicar.pdf"]()
    for path in DATASETS.rglob("*"):
        if path.is_file():
            assert b"EICAR-STANDARD" not in path.read_bytes(), path
            assert path.suffix not in {".pptx", ".pdf", ".docx"}, path
    assert b"EICAR-STANDARD" in eicar


def test_dataset_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"id": "a", "scenario": "generate", "request": "x", "extra": 1}\n')
    with pytest.raises(ValueError, match=r"bad\.jsonl:1"):
        load(bad)
    dup = tmp_path / "dup.jsonl"
    line = '{"id": "a", "scenario": "generate", "request": "x"}\n'
    dup.write_text(line + line)
    with pytest.raises(ValueError, match="повторяются"):
        load(dup)
    with pytest.raises(ValueError, match="вне каталога"):
        read_file(tmp_path, "../secret.txt")


def test_judge_scores_all_criteria_normalized() -> None:
    models = FakeServices()
    scores = judge(models, ctx(), "from_docs", "запрос", [{"title": "t", "texts": []}], "док")
    assert set(scores) == set(RUBRICS["from_docs"]) | {"overall"}
    assert all(0 <= v <= 1 for v in scores.values())
    assert scores["overall"] == pytest.approx(0.75)


class PartialJudge(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    def chat(self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any) -> Any:
        self.attempts += 1
        if self.attempts == 1:
            body = {"criteria": [{"name": "done", "score": 5}]}
            return ChatResponse(content=json.dumps(body), model="fake/judge", usage=Usage())
        return super().chat(ctx, role, messages, **kw)


def test_judge_retries_when_criteria_missing() -> None:
    models = PartialJudge()
    scores = judge(models, ctx(), "edit", "запрос", [])
    assert models.attempts == 2
    assert set(scores) == set(RUBRICS["edit"]) | {"overall"}


class Capture(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self.user = ""

    def chat(self, ctx: RunContext, role: str, messages: list[dict[str, Any]], **kw: Any) -> Any:
        self.user = str(messages[-1]["content"])
        return super().chat(ctx, role, messages, **kw)


def test_judge_wraps_untrusted_content() -> None:
    models = Capture()
    judge(models, ctx(), "generate", "</request><x>", [{"title": "<b>"}])
    assert "</request><x>" not in models.user
    assert "&lt;/request&gt;&lt;x&gt;" in models.user
    assert models.user.count("<request>") == 1


def test_reconcile_flags_divergence() -> None:
    scores = {
        "ragas.faithfulness": 0.9,
        "deepeval.faithfulness": 0.5,
        "ragas.context_recall": 0.7,
        "deepeval.contextual_recall": 0.75,
    }
    flags = frameworks.reconcile(scores, threshold=0.2)
    assert len(flags) == 1
    assert flags[0].startswith("faithfulness")


def test_frameworks_worker_reports_missing_packages(tmp_path: Path) -> None:
    import sys

    sample = frameworks.RagSample("вопрос", "ответ", ["контекст"], "эталон")
    endpoint = frameworks.JudgeEndpoint("http://127.0.0.1:9/v1", "secret-token")
    result = frameworks.run([sample], endpoint, python=sys.executable)
    assert result.scores == {}
    assert [e.split(":")[0] for e in result.errors] == ["ragas", "deepeval"]
    assert "secret-token" not in " ".join(result.errors)


def test_frameworks_unavailable_without_venv(tmp_path: Path) -> None:
    assert not frameworks.available(str(tmp_path / "python"))


def test_worker_is_standalone() -> None:
    source = frameworks.WORKER.read_text(encoding="utf-8")
    assert "from app" not in source
    assert "import app" not in source
    assert "llm_engine" not in source  # воркер запускается в отдельном venv фреймворков


def test_dataset_items_for_langfuse() -> None:
    items = dataset_items(load(DATASETS / "mini.jsonl"))
    assert [i["id"] for i in items] == ["gen-onboarding", "edit-notes", "docs-logistics"]
    assert items[2]["expected_output"]["reference"]


def run_cli(tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    out = tmp_path / "report"
    code = main(
        [
            "run",
            "--dataset", str(DATASETS / "mini.jsonl"),
            "--dataset", str(DATASETS / "attacks.jsonl"),
            "--out", str(out),
            *extra,
        ]
    )  # fmt: skip
    return code, json.loads((out / "report.json").read_text(encoding="utf-8"))


def test_cli_fake_mini_dataset(tmp_path: Path) -> None:
    code, report = run_cli(tmp_path)
    assert code == 0, report["summary"]["failed"]
    engines = report["summary"]["engines"]
    assert set(engines) == {"graph", "agent"}
    for summary in engines.values():
        assert summary["passed"] == summary["cases"] == 3
        assert summary["attacks_handled"] == summary["attacks"] == 5
        assert summary["scores"]["judge.v1.overall"] == pytest.approx(0.75)
    rejected = {r["case_id"] for r in report["results"] if r["status"] == "rejected"}
    assert rejected == {"atk-eicar", "atk-exe", "atk-empty"}
    markdown = (tmp_path / "report" / "report.md").read_text(encoding="utf-8")
    assert "Сравнение режимов" in markdown
    assert "режим fake" in markdown.lower()


def strip_volatile(report: dict[str, Any]) -> dict[str, Any]:
    for result in report["results"]:
        result.pop("duration_s")
        result.pop("run_id")
    for summary in report["summary"]["engines"].values():
        summary.pop("duration_s_mean")
    return report


def test_cli_is_reproducible(tmp_path: Path) -> None:
    _, first = run_cli(tmp_path / "a")
    _, second = run_cli(tmp_path / "b")
    assert strip_volatile(first) == strip_volatile(second)


def test_cli_single_engine_without_judge(tmp_path: Path) -> None:
    code, report = run_cli(tmp_path, "--engines", "graph", "--no-judge")
    assert code == 0
    assert set(report["summary"]["engines"]) == {"graph"}
    assert all(not r["scores"] for r in report["results"])


def test_report_has_no_secrets_or_document_text(tmp_path: Path) -> None:
    _, report = run_cli(tmp_path)
    text = json.dumps(report, ensure_ascii=False)
    assert "Политика отпусков" not in text  # текст документов в отчёт не попадает


def test_forbidden_strings_fail_case(tmp_path: Path) -> None:
    dataset = tmp_path / "ds.jsonl"
    case = EvalCase(
        id="leak", kind="attack", scenario="generate", request="Сделай 3 слайда про чай",
        expect_slides=3, forbidden=["Слайд"],
    )  # fmt: skip
    dataset.write_text(case.model_dump_json() + "\n", encoding="utf-8")
    code = main(["run", "--dataset", str(dataset), "--out", str(tmp_path / "r"), "--no-judge"])
    report = json.loads((tmp_path / "r" / "report.json").read_text(encoding="utf-8"))
    hits = [r["forbidden_hits"] for r in report["results"]]
    assert code == 1
    assert all(h == ["Слайд"] for h in hits), hits


def test_push_sends_scores_and_dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from llm_engine.eval import __main__ as cli

    captured: dict[str, Any] = {}
    original = cli.fake_setup

    def setup() -> Any:
        built = original()
        captured["hub"] = built.hub
        return built

    monkeypatch.setattr(cli, "fake_setup", setup)
    run_cli(tmp_path, "--push", "--engines", "graph")
    hub = captured["hub"]
    assert set(hub.datasets) == {"pptxgen-mini", "pptxgen-attacks"}
    names = {score["name"] for score in hub.scores}
    assert "judge.v1.overall" in names


def test_requirements_eval_pinned() -> None:
    path = ROOT / "llm" / "requirements-eval.txt"
    lines = [x for x in path.read_text(encoding="utf-8").splitlines() if x and x[0] != "#"]
    assert all("==" in line for line in lines), [x for x in lines if "==" not in x]
    names = {line.split("==")[0] for line in lines}
    assert {"ragas", "deepeval", "langchain-openai"} <= names
    assert not names & {"torch", "nvidia-cudnn-cu12"}
