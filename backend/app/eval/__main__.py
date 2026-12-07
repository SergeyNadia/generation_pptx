"""CLI оценки: `python -m app.eval run --dataset eval/datasets/mini.jsonl --mode fake`.

Команды:
- run      — прогнать датасет и записать отчёт (оценки и датасет — в Langfuse с --push);
- prompts  — `prompts push`: встроенные системные промпты → Langfuse (метка production);
- autofix  — автоисправление промпта по провалам датасета (замечание п. 7), см. autofix.py.

Режимы:
- fake  — порты в памяти и фейковые модели: проверка конвейера оценки (CI, без ключей);
- stack — внутри контейнера backend (`docker compose exec backend python -m app.eval …`):
  настоящие базы, mcp, llm и провайдер. Все вызовы — через mcp с правом eval в JWT;
  судья — роль judge, его семейство проверяет llm.
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.gateway_api import SCOPE_EVAL, SCOPE_TOOLS
from pptxgen_contracts.llm_api import DatasetItemIn
from pptxgen_contracts.service_auth import MAX_TTL_S
from pydantic import SecretStr

from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.ports import RunContext
from app.core.prompt_store import BUNDLED, FIXABLE, PromptStore
from app.eval import autofix, frameworks
from app.eval.dataset import EvalCase, load
from app.eval.fake import EvalFakeModels, fake_agent_model
from app.eval.judge import RUBRIC_VERSION
from app.eval.report import write
from app.eval.runner import CaseResult, EvalConfig, EvalRunner, FrameworkEndpoint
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
    from app.adapters.mcp_client import McpModelClient
    from app.main import production_container, startup

    settings = Settings()
    base = production_container(settings, startup(settings))
    if not isinstance(base.models, McpModelClient):
        raise PreflightError("режим stack: ожидался клиент mcp")
    models = base.models.with_eval_scope()
    container = replace(base, models=models, background=False, queue=None)
    judge_status = models.llm_health().get("checks", {}).get("role:judge", "missing")
    if not str(judge_status).startswith("ok"):
        # судья того же семейства, что генератор, завышает оценки (раздел 5.4)
        raise PreflightError(f"роль judge не готова: {judge_status}")
    signer = ServiceTokenSigner(
        settings.service_id, settings.service_jwt_private_key.get_secret_value(), MAX_TTL_S
    )

    def endpoint(ctx: RunContext) -> frameworks.JudgeEndpoint:
        # RAGAS и DeepEval ходят в шлюз mcp; токен на один кейс (до 5 минут)
        context = {"run_id": str(ctx.run_id), "job_id": str(ctx.job_id), "step": "eval:frameworks"}
        token = signer.sign("mcp", ctx.owner_id, scope=[SCOPE_TOOLS, SCOPE_EVAL], context=context)
        return frameworks.JudgeEndpoint(f"{settings.mcp_url.rstrip('/')}/v1", token, {})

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


def with_prompt_labels(container: Container, labels: dict[str, str]) -> Container:
    """Тот же контейнер, но промпты с указанными метками (candidate) вместо production."""
    fresh = replace(container)
    fresh._prompts = PromptStore(container.models, ttl_s=0, labels=labels)
    return fresh


def build(mode: str) -> tuple[Container, FrameworkEndpoint | None]:
    if mode == "stack":
        return stack_container()
    return fake_container(), None


def evaluate(
    container: Container,
    cases: list[EvalCase],
    config: EvalConfig,
    endpoint: FrameworkEndpoint | None,
) -> list[CaseResult]:
    return EvalRunner(container, config, endpoint).run(cases)


def common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dataset", type=Path, action="append", required=True)
    parser.add_argument("--mode", choices=("fake", "stack"), default="fake")
    parser.add_argument("--engines", default="graph,agent")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--no-judge", action="store_true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.eval")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="прогнать датасет и записать отчёт")
    common_args(run)
    run.add_argument("--frameworks", action="store_true", help="RAGAS и DeepEval (extra eval)")
    run.add_argument("--threshold", type=float, default=0.2, help="порог сверки фреймворков")
    run.add_argument("--push", action="store_true", help="оценки и датасет — в Langfuse")
    prompts = sub.add_parser("prompts", help="встроенные промпты → Langfuse")
    prompts.add_argument("action", choices=("push", "list"))
    prompts.add_argument("--mode", choices=("fake", "stack"), default="stack")
    fix = sub.add_parser("autofix", help="исправить промпт по провалам датасета (через mcp)")
    common_args(fix)
    fix.add_argument("--prompt", choices=FIXABLE, required=True)
    fix.add_argument("--min-score", type=float, default=0.7, help="порог провала по судье")
    args = parser.parse_args(argv)

    if args.command == "prompts":
        return prompts_command(args)

    cases: list[EvalCase] = []
    for path in args.dataset:
        cases += load(path)
    engines = tuple(e for e in args.engines.split(",") if e)
    if not set(engines) <= {"graph", "agent"}:
        parser.error("--engines: только graph и agent")
    try:
        container, endpoint = build(args.mode)
    except PreflightError as error:
        print(f"preflight: {error}", file=sys.stderr)
        return 2
    if args.command == "autofix":
        return autofix_command(args, container, endpoint, cases, engines)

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
    results = evaluate(container, cases, config, endpoint)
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


def prompts_command(args: argparse.Namespace) -> int:
    container, _ = build(args.mode)
    models: Any = container.models
    for spec in BUNDLED.values():
        if args.action == "list":
            print(f"{spec.name}: переменные {sorted(spec.variables)}, инварианты {spec.invariants}")
            continue
        result = models.publish_prompt(spec.name, spec.text, list(spec.invariants))
        state = "создан" if result.get("created") else "уже есть"
        print(f"{spec.name}: {state}, версия {result.get('version')}")
    return 0


def autofix_command(
    args: argparse.Namespace,
    container: Container,
    endpoint: FrameworkEndpoint | None,
    cases: list[EvalCase],
    engines: tuple[str, ...],
) -> int:
    client: Any = container.models
    config = EvalConfig(
        dataset_dir=args.dataset[0].parent, engines=engines, use_judge=not args.no_judge
    )

    def meta(label: str) -> dict[str, Any]:
        return {
            "dataset": ", ".join(p.name for p in args.dataset) + f" — {args.prompt}: {label}",
            "mode": args.mode,
            "engines": list(engines),
            "rubric": RUBRIC_VERSION,
            "reconcile_threshold": 0.2,
            "frameworks": False,
        }

    baseline = evaluate(container, cases, config, endpoint)
    write(args.out / "baseline", meta("production"), baseline)
    proposal, found = autofix.propose(client, args.prompt, baseline, args.min_score)
    if proposal is None:
        report = autofix.AutofixReport(
            args.prompt, "no_failures", "провалов нет — исправлять нечего"
        )
        autofix.write_report(args.out, report)
        print(f"{args.prompt}: {report.reason}")
        return 0
    candidate_container = with_prompt_labels(container, {args.prompt: "candidate"})
    candidate = evaluate(candidate_container, cases, config, endpoint)
    write(args.out / "candidate", meta("candidate"), candidate)
    decision = autofix.decide(client, proposal, baseline, candidate)
    report = autofix.AutofixReport(
        prompt=args.prompt,
        status="promoted" if decision.promoted else "kept",
        reason=decision.reason,
        baseline=decision.baseline,
        candidate=decision.candidate,
        failures=len(found),
        version=proposal.version,
        rationale=proposal.rationale,
    )
    autofix.write_report(args.out, report)
    verdict = "переведён в production" if decision.promoted else "production не изменён"
    print(f"{args.prompt}: кандидат v{proposal.version} {verdict} ({decision.reason})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
