"""CLI оценки: `python -m app.eval run --dataset eval/datasets/mini.jsonl --mode fake`.

Режимы:
- fake  — порты в памяти и фейковые модели: проверка конвейера оценки (CI, без ключей);
- stack — внутри контейнера backend (`docker compose exec backend python -m app.eval …`):
  настоящие базы, llm и провайдер; судья — роль judge, его семейство проверяет llm.
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts.llm_api import (
    HEADER_BUDGET_USD,
    HEADER_OWNER_ID,
    HEADER_RUN_ID,
    HEADER_STEP,
    DatasetItemIn,
)
from pydantic import SecretStr

from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import RunContext
from app.eval import frameworks
from app.eval.dataset import EvalCase, load
from app.eval.fake import EvalFakeModels, fake_agent_model
from app.eval.judge import RUBRIC_VERSION
from app.eval.report import write
from app.eval.runner import EvalConfig, EvalRunner, FrameworkEndpoint
from app.settings import Settings


class PreflightError(RuntimeError):
    pass


def fake_container() -> Container:
    settings = Settings(env="test", jwt_secret=SecretStr("eval-" + "s" * 40))
    files = MemoryFileStore()
    return Container(
        settings,
        MemoryRepository(),
        files,
        EvalFakeModels(files),
        checkpointer=InMemorySaver(),
        autostart=False,
        agent_model=fake_agent_model,
    )


def stack_container() -> tuple[Container, FrameworkEndpoint]:
    from app.adapters.llm_client import HttpModelClient
    from app.main import production_container, startup

    settings = Settings()
    container = replace(production_container(settings, startup(settings)), background=False)
    models = container.models
    if not isinstance(models, HttpModelClient):
        raise PreflightError("режим stack: ожидался HTTP-клиент llm")
    judge_status = models.health().get("checks", {}).get("role:judge", "missing")
    if not str(judge_status).startswith("ok"):
        # судья того же семейства, что генератор, завышает оценки (раздел 5.4)
        raise PreflightError(f"роль judge не готова: {judge_status}")
    token = settings.llm_service_token.get_secret_value()

    def endpoint(ctx: RunContext) -> frameworks.JudgeEndpoint:
        headers = {
            HEADER_RUN_ID: str(ctx.run_id),
            HEADER_OWNER_ID: ctx.owner_id,
            HEADER_BUDGET_USD: str(ctx.budget_usd),
            HEADER_STEP: "eval:frameworks",
        }
        return frameworks.JudgeEndpoint(f"{settings.llm_url.rstrip('/')}/v1", token, headers)

    return container, endpoint


def dataset_items(cases: list[EvalCase]) -> list[DatasetItemIn]:
    return [
        DatasetItemIn(
            id=case.id,
            input={"request": case.request, "scenario": case.scenario, "files": case.files},
            expected_output={
                "expect": case.expect,
                "slides": case.expect_slides,
                "reference": case.reference,
                "forbidden": case.forbidden,
            },
            metadata={"kind": case.kind},
        )
        for case in cases
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.eval")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="прогнать датасет и записать отчёт")
    run.add_argument("--dataset", type=Path, action="append", required=True)
    run.add_argument("--mode", choices=("fake", "stack"), default="fake")
    run.add_argument("--engines", default="graph,agent")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--no-judge", action="store_true")
    run.add_argument("--frameworks", action="store_true", help="RAGAS и DeepEval (extra eval)")
    run.add_argument("--threshold", type=float, default=0.2, help="порог сверки фреймворков")
    run.add_argument("--push", action="store_true", help="оценки и датасет — в Langfuse")
    args = parser.parse_args(argv)

    cases: list[EvalCase] = []
    for path in args.dataset:
        cases += load(path)
    engines = tuple(e for e in args.engines.split(",") if e)
    if not set(engines) <= {"graph", "agent"}:
        parser.error("--engines: только graph и agent")
    endpoint: FrameworkEndpoint | None = None
    try:
        if args.mode == "stack":
            container, endpoint = stack_container()
        else:
            container = fake_container()
    except PreflightError as error:
        print(f"preflight: {error}", file=sys.stderr)
        return 2
    if args.frameworks and args.mode == "fake":
        print("RAGAS/DeepEval в режиме fake не запускаются (нужна модель-судья)", file=sys.stderr)
    if args.frameworks and args.mode == "stack" and not frameworks.available():
        print(f"нет {frameworks.eval_python()}: образ без EVAL_FRAMEWORKS=true", file=sys.stderr)
        return 2
    config = EvalConfig(
        dataset_dir=args.dataset[0].parent,
        engines=engines,
        use_judge=not args.no_judge,
        use_frameworks=args.frameworks and args.mode == "stack",
        reconcile_threshold=args.threshold,
        push_scores=args.push,
    )
    if args.push:
        for path in args.dataset:
            container.models.push_dataset(f"pptxgen-{path.stem}", dataset_items(load(path)))
    results = EvalRunner(container, config, endpoint).run(cases)
    meta = {
        "dataset": ", ".join(p.name for p in args.dataset),
        "mode": args.mode,
        "engines": list(engines),
        "rubric": RUBRIC_VERSION,
        "reconcile_threshold": args.threshold,
        "frameworks": config.use_frameworks,
    }
    summary = write(args.out, meta, results)
    for engine, s in summary["engines"].items():
        print(
            f"{engine}: кейсы {s['passed']}/{s['cases']}, атаки {s['attacks_handled']}/"
            f"{s['attacks']}, ${s['cost_usd_total']:.4f}"
        )
    return 0 if not summary["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
