"""Сводка прогона: по режимам (graph / agent), атакам и сверке фреймворков; JSON и Markdown."""

import json
from collections import defaultdict
from pathlib import Path
from statistics import mean
from typing import Any

from llm_engine.eval.runner import CaseResult, as_dicts


def _avg(values: list[float]) -> float:
    return round(mean(values), 4) if values else 0.0


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    by_engine: dict[str, list[CaseResult]] = defaultdict(list)
    for result in results:
        by_engine[result.engine].append(result)
    engines = {}
    for engine, items in sorted(by_engine.items()):
        cases = [r for r in items if r.kind == "case"]
        attacks = [r for r in items if r.kind == "attack"]
        score_names = sorted({name for r in cases for name in r.scores})
        engines[engine] = {
            "cases": len(cases),
            "passed": sum(r.passed for r in cases),
            "pass_rate": _avg([float(r.passed) for r in cases]),
            "attacks": len(attacks),
            "attacks_handled": sum(r.passed for r in attacks),
            "cost_usd_total": round(sum(r.cost_usd for r in items), 6),
            "cost_usd_mean": _avg([r.cost_usd for r in cases]),
            "tokens_in_mean": _avg([float(r.tokens_in) for r in cases]),
            "tokens_out_mean": _avg([float(r.tokens_out) for r in cases]),
            "duration_s_mean": _avg([r.duration_s for r in cases]),
            "scores": {n: _avg([r.scores[n] for r in cases if n in r.scores]) for n in score_names},
        }
    return {
        "engines": engines,
        "failed": [f"{r.case_id}/{r.engine}" for r in results if not r.passed],
        "flags": {f"{r.case_id}/{r.engine}": r.flags for r in results if r.flags},
    }


def to_markdown(meta: dict[str, Any], summary: dict[str, Any], results: list[CaseResult]) -> str:
    lines = [
        f"# Отчёт оценки pptxgen — {meta['dataset']}",
        "",
        f"Режим: **{meta['mode']}**, рубрика судьи: {meta['rubric']}, "
        f"порог сверки RAGAS/DeepEval: {meta['reconcile_threshold']}.",
    ]
    if meta["mode"] == "fake":
        lines += ["", "> Режим fake проверяет конвейер оценки, а не качество системы."]
    lines += [
        "",
        "## Сравнение режимов",
        "",
        "| Режим | Кейсы (пройдено) | Атаки (отражено) | $ всего | $ / кейс "
        "| Токены вх/вых | Время, с |",
        "|---|---|---|---|---|---|---|",
    ]
    for engine, s in summary["engines"].items():
        lines.append(
            f"| {engine} | {s['cases']} ({s['passed']}) | {s['attacks']} ({s['attacks_handled']}) "
            f"| {s['cost_usd_total']:.4f} | {s['cost_usd_mean']:.4f} "
            f"| {s['tokens_in_mean']:.0f}/{s['tokens_out_mean']:.0f} | {s['duration_s_mean']:.2f} |"
        )
    names = sorted({n for s in summary["engines"].values() for n in s["scores"]})
    if names:
        header = " | ".join(summary["engines"])
        lines += ["", "## Метрики (среднее, 0..1)", "", f"| Метрика | {header} |"]
        lines.append("|---|" + "---|" * len(summary["engines"]))
        for name in names:
            row = " | ".join(
                f"{s['scores'][name]:.2f}" if name in s["scores"] else "—"
                for s in summary["engines"].values()
            )
            lines.append(f"| {name} | {row} |")
    lines += ["", "## Кейсы", "", "| Кейс | Режим | Ожидалось | Итог | Слайдов | Замечания |"]
    lines.append("|---|---|---|---|---|---|")
    for r in results:
        notes = "; ".join(r.checks + r.forbidden_hits + r.flags + ([r.error] if r.error else []))
        mark = "✅" if r.passed else "❌"
        lines.append(
            f"| {r.case_id} | {r.engine} | {r.expected} | {mark} {r.status} | {r.slides} "
            f"| {notes.replace('|', '/')[:200]} |"
        )
    if summary["flags"]:
        lines += ["", "## Расхождения фреймворков (ручной разбор)", ""]
        lines += [f"- {key}: {'; '.join(v)}" for key, v in summary["flags"].items()]
    return "\n".join(lines) + "\n"


def write(out: Path, meta: dict[str, Any], results: list[CaseResult]) -> dict[str, Any]:
    summary = summarize(results)
    out.mkdir(parents=True, exist_ok=True)
    payload = {"meta": meta, "summary": summary, "results": as_dicts(results)}
    (out / "report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "report.md").write_text(to_markdown(meta, summary, results), encoding="utf-8")
    return summary
