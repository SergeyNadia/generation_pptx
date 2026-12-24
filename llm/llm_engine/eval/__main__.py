"""CLI оценки в llm: `python -m llm_engine.eval run --dataset eval/datasets/mini.jsonl --mode fake`.

Команды:
- run      — прогнать датасет и записать отчёт (оценки и датасет — в Langfuse с --push);
- prompts  — `prompts push`: встроенные системные промпты → Langfuse (метка production);
- autofix  — автоисправление промпта по провалам датасета, см. autofix.py.

Режимы:
- fake  — FakeServices (models и mcp в памяти), Langfuse в памяти: проверка конвейера оценки
  (CI, без ключей);
- stack — внутри контейнера llm (`docker compose exec llm python -m llm_engine.eval …`):
  настоящие models, mcp (с правом eval в JWT; доступ mcp спрашивает у backend), Langfuse;
  судья — роль judge, его семейство проверяет models при старте.
"""

import argparse
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from pptxgen_contracts.gateway_api import SCOPE_MODELS
from pptxgen_contracts.service_auth import MAX_TTL_S

from llm_engine.core.prompt_fixer import PromptFixer
from llm_engine.core.prompt_store import BUNDLED, FIXABLE, PromptStore
from llm_engine.core.runner import JobRunner
from llm_engine.engine import build_runner
from llm_engine.eval import autofix, frameworks
from llm_engine.eval.dataset import EvalCase, load
from llm_engine.eval.fake import fake_agent_model
from llm_engine.eval.judge import RUBRIC_VERSION
from llm_engine.eval.report import write
from llm_engine.eval.runner import CaseResult, EvalConfig, EvalRunner, FrameworkEndpoint
from llm_engine.fakes import FakeServices
from llm_engine.langfuse_hub import Hub, MemoryHub
from llm_engine.ports import RunContext, Services
from llm_engine.settings import Settings


class PreflightError(RuntimeError):
    pass


class Setup:
    """Всё для прогона: порты, Langfuse, фабрика runner-а с нужными метками промптов."""

    def __init__(
        self,
        settings: Settings,
        services: Services,
        hub: Hub,
        model_factory: Callable[..., Any] | None,
        endpoint: FrameworkEndpoint | None = None,
    ) -> None:
        self.settings = settings
        self.services = services
        self.hub = hub
        self.model_factory = model_factory
        self.endpoint = endpoint

    def runner_factory(
        self, labels: dict[str, str] | None = None
    ) -> Callable[[Services], JobRunner]:
        def factory(services: Services) -> JobRunner:
            prompts = PromptStore(self.hub, ttl_s=0, labels=labels or {})
            model = self.model_factory if self.model_factory is not None else None
            return build_runner(self.settings, services, prompts, InMemorySaver(), model)

        return factory

    def fixer(self) -> PromptFixer:
        return PromptFixer(
            self.hub, self.services, self.settings.autofix_min_gain, self.settings.autofix_max_drop
        )


def fake_setup() -> Setup:
    return Setup(Settings(env="test"), FakeServices(), MemoryHub(), fake_agent_model)


def stack_setup() -> Setup:
    from llm_engine.clients.mcp import McpClient
    from llm_engine.clients.models import ModelsClient
    from llm_engine.core.agent import models_chat_model
    from llm_engine.db.migrate import make_engine, upgrade
    from llm_engine.gateway import Gateway
    from llm_engine.main import make_hub, make_signer, make_tracer
    from llm_engine.usage import UsageStore

    settings = Settings()
    settings.check_secrets()
    db = make_engine(settings)
    upgrade(db)
    signer = make_signer(settings)
    models = ModelsClient(settings.models_url, signer, settings.models_timeout_s)
    judge_status = models.health().get("checks", {}).get("role:judge", "missing")
    if not str(judge_status).startswith("ok"):
        # судья того же семейства, что генератор, завышает оценки (раздел 5.4)
        raise PreflightError(f"роль judge не готова: {judge_status}")
    mcp = McpClient(settings.mcp_url, signer, settings.mcp_timeout_s).with_eval_scope()
    gateway = Gateway(models, mcp, UsageStore(db), make_tracer(settings), settings.max_budget_usd)
    long_signer = type(signer)(
        "llm", settings.service_jwt_private_key.get_secret_value(), MAX_TTL_S
    )

    def endpoint(ctx: RunContext) -> frameworks.JudgeEndpoint:
        # RAGAS и DeepEval ходят в models; токен на один кейс (до 5 минут)
        context = {
            "run_id": str(ctx.run_id),
            "job_id": str(ctx.job_id),
            "budget_usd": str(gateway.budget_left(ctx)),
            "step": "eval:frameworks",
        }
        token = long_signer.sign("models", ctx.owner_id, scope=[SCOPE_MODELS], context=context)
        return frameworks.JudgeEndpoint(f"{settings.models_url.rstrip('/')}/v1", token, {})

    factory = models_chat_model(gateway, signer, settings.models_url, settings.models_timeout_s)
    return Setup(settings, gateway, make_hub(settings), factory, endpoint)


def build(mode: str) -> Setup:
    return stack_setup() if mode == "stack" else fake_setup()


def dataset_items(cases: list[EvalCase]) -> list[dict[str, Any]]:
    return [
        {
            "id": case.id,
            "input": {"request": case.request, "scenario": case.scenario, "files": case.files},
            "expected_output": {
                "expect": case.expect,
                "slides": case.expect_slides,
                "reference": case.reference,
                "forbidden": case.forbidden,
            },
            "metadata": {"kind": case.kind},
        }
        for case in cases
    ]


def evaluate(
    setup: Setup,
    cases: list[EvalCase],
    config: EvalConfig,
    labels: dict[str, str] | None = None,
) -> list[CaseResult]:
    runner = EvalRunner(
        setup.runner_factory(labels), setup.services, config, setup.hub, setup.endpoint
    )
    return runner.run(cases)


def common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dataset", type=Path, action="append", required=True)
    parser.add_argument("--mode", choices=("fake", "stack"), default="fake")
    parser.add_argument("--engines", default="graph,agent")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--budget", type=Decimal, default=Decimal("0.20"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m llm_engine.eval")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="прогнать датасет и записать отчёт")
    common_args(run)
    run.add_argument("--frameworks", action="store_true", help="RAGAS и DeepEval (extra eval)")
    run.add_argument("--threshold", type=float, default=0.2, help="порог сверки фреймворков")
    run.add_argument("--push", action="store_true", help="оценки и датасет — в Langfuse")
    prompts = sub.add_parser("prompts", help="встроенные промпты → Langfuse")
    prompts.add_argument("action", choices=("push", "list"))
    prompts.add_argument("--mode", choices=("fake", "stack"), default="stack")
    prompts.add_argument(
        "--update",
        action="store_true",
        help="push: если встроенный текст изменился — новая версия с меткой production",
    )
    fix = sub.add_parser("autofix", help="исправить промпт по провалам датасета")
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
        setup = build(args.mode)
    except PreflightError as error:
        print(f"preflight: {error}", file=sys.stderr)
        return 2
    if args.command == "autofix":
        return autofix_command(args, setup, cases, engines)

    if args.frameworks and args.mode == "fake":
        print("RAGAS/DeepEval в режиме fake не запускаются (нужна модель-судья)", file=sys.stderr)
    if args.frameworks and args.mode == "stack" and not frameworks.available():
        print(f"нет {frameworks.eval_python()}: образ без EVAL_FRAMEWORKS=true", file=sys.stderr)
        return 2
    config = EvalConfig(
        dataset_dir=args.dataset[0].parent,
        engines=engines,
        budget_usd=args.budget,
        use_judge=not args.no_judge,
        use_frameworks=args.frameworks and args.mode == "stack",
        reconcile_threshold=args.threshold,
        push_scores=args.push,
    )
    if args.push:
        for path in args.dataset:
            setup.hub.push_dataset(f"pptxgen-{path.stem}", dataset_items(load(path)))
    results = evaluate(setup, cases, config)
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
    setup = build(args.mode)
    for spec in BUNDLED.values():
        if args.action == "list":
            print(f"{spec.name}: переменные {sorted(spec.variables)}, инварианты {spec.invariants}")
            continue
        current = setup.hub.get_prompt(spec.name, "production")
        if current.found and (current.text == spec.text or not args.update):
            same = "совпадает" if current.text == spec.text else "отличается (нужен --update)"
            print(f"{spec.name}: уже есть, версия {current.version}, текст {same}")
            continue
        config = {"invariants": list(spec.invariants), "source": "bundled"}
        version = setup.hub.create_prompt(
            spec.name, spec.text, ["production"], config, "встроенный текст из llm"
        )
        print(f"{spec.name}: {'обновлён' if current.found else 'создан'}, версия {version}")
    return 0


def autofix_command(
    args: argparse.Namespace, setup: Setup, cases: list[EvalCase], engines: tuple[str, ...]
) -> int:
    config = EvalConfig(
        dataset_dir=args.dataset[0].parent,
        engines=engines,
        budget_usd=args.budget,
        use_judge=not args.no_judge,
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

    fixer = setup.fixer()
    baseline = evaluate(setup, cases, config)
    write(args.out / "baseline", meta("production"), baseline)
    proposal, found = autofix.propose(fixer, args.prompt, baseline, args.min_score)
    if proposal is None:
        report = autofix.AutofixReport(
            args.prompt, "no_failures", "провалов нет — исправлять нечего"
        )
        autofix.write_report(args.out, report)
        print(f"{args.prompt}: {report.reason}")
        return 0
    candidate = evaluate(setup, cases, config, {args.prompt: "candidate"})
    write(args.out / "candidate", meta("candidate"), candidate)
    decision = autofix.decide(fixer, proposal, baseline, candidate)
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
