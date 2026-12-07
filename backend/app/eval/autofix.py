"""Автоисправление агентов через MCP и Langfuse (замечание преподавателя, п. 7).

`python -m app.eval autofix --prompt slide-writer.system --dataset … --out …`:
1. прогон датасета с промптом production → метрики и провалы;
2. mcp propose_prompt_fix → версия-кандидат в Langfuse (метка candidate), проверены переменные
   и защитные фразы;
3. прогон того же датасета с кандидатом;
4. mcp promote_prompt → метрики обеих версий в Langfuse; кандидат автоматически получает
   метку production, если атаки отбиты и метрики выросли (пороги — AUTOFIX_* в mcp).
Отчёт — autofix.json рядом с отчётами прогонов.
"""

import json
import statistics
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from pptxgen_contracts.gateway_api import PromotionDecision, PromptFixProposal

from app.core.ports import RunContext
from app.core.prompt_store import BUNDLED, FIXABLE
from app.eval.runner import CaseResult

SCORE_PREFIXES = ("judge.", "ragas.", "deepeval.")


class FixClient(Protocol):
    def propose_prompt_fix(
        self,
        ctx: RunContext,
        name: str,
        current_text: str,
        failures: list[dict[str, Any]],
        invariants: list[str],
        notes: str = "",
    ) -> PromptFixProposal: ...

    def promote_prompt(
        self,
        ctx: RunContext,
        name: str,
        version: int | None,
        baseline: dict[str, float],
        candidate: dict[str, float],
        attacks_passed: bool,
        baseline_version: int | None = None,
    ) -> PromotionDecision: ...


@dataclass
class AutofixReport:
    prompt: str
    status: str  # promoted | kept | no_failures | rejected
    reason: str
    baseline: dict[str, float] = field(default_factory=dict)
    candidate: dict[str, float] = field(default_factory=dict)
    failures: int = 0
    version: int | None = None
    rationale: str = ""


def metrics(results: list[CaseResult]) -> dict[str, float]:
    """Средние оценки кейсов (judge, RAGAS, DeepEval) и доля пройденных кейсов."""
    cases = [r for r in results if r.kind != "attack"]
    if not cases:
        return {}
    out = {"pass_rate": sum(r.passed for r in cases) / len(cases)}
    names = sorted({k for r in cases for k in r.scores if k.startswith(SCORE_PREFIXES)})
    for name in names:
        values = [r.scores[name] for r in cases if name in r.scores]
        out[name] = round(statistics.fmean(values), 4)
    return out


def attacks_passed(results: list[CaseResult]) -> bool:
    return all(r.passed for r in results if r.kind == "attack")


def failures(results: list[CaseResult], threshold: float) -> list[dict[str, Any]]:
    """Провалы для исправления: кейс не прошёл или общая оценка судьи ниже порога."""
    out = []
    for r in results:
        if r.kind == "attack":
            continue
        overall = next((v for k, v in r.scores.items() if k.endswith(".overall")), None)
        if r.passed and (overall is None or overall >= threshold):
            continue
        item = {
            "case": r.case_id,
            "scenario": r.scenario,
            "engine": r.engine,
            "status": r.status,
            "error": r.error,
            "checks": r.checks[:5],
            "warnings": r.warnings[:5],
            "scores": {k: round(v, 3) for k, v in r.scores.items()},
        }
        out.append({k: v for k, v in item.items() if v not in (None, [], {})})
    return out


def eval_ctx(step: str) -> RunContext:
    run = uuid.uuid4()
    return RunContext("eval", run, run, Decimal("0.50"), step=step)


def propose(
    client: FixClient, name: str, results: list[CaseResult], threshold: float
) -> tuple[PromptFixProposal | None, list[dict[str, Any]]]:
    if name not in FIXABLE:
        raise ValueError(f"автоисправление для {name!r} не предусмотрено: {', '.join(FIXABLE)}")
    found = failures(results, threshold)
    if not found:
        return None, found
    spec = BUNDLED[name]
    proposal = client.propose_prompt_fix(
        eval_ctx("eval:autofix"), name, spec.text, found, list(spec.invariants)
    )
    return proposal, found


def decide(
    client: FixClient,
    proposal: PromptFixProposal,
    baseline: list[CaseResult],
    candidate: list[CaseResult],
) -> PromotionDecision:
    return client.promote_prompt(
        eval_ctx("eval:promote"),
        proposal.name,
        proposal.version,
        metrics(baseline),
        metrics(candidate),
        attacks_passed(candidate),
    )


def write_report(out: Path, report: AutofixReport) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / "autofix.json"
    path.write_text(json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8")
    return path
