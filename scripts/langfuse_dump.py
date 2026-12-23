"""Выгрузка последних запусков из Langfuse (шаги plan, slide, agent) в out/langfuse_dump.json.

Читает Observations API v2 (`/api/public/v2/observations`, курсорная пагинация): старый
`/api/public/traces` в Langfuse отвечает 410 Gone. Вызовы группируются по трейсу (один трейс —
один run_id), берутся последние `--traces` трейсов за `--hours` часов.

Ключи — из .env (LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY) или окружения;
в файл и на экран они не выводятся. Длинный текст сообщений обрезается.

    uv run python scripts/langfuse_dump.py --traces 3
    uv run python scripts/langfuse_dump.py --traces 5 --hours 48 --steps plan,agent
"""

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
KEYS = ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
FIELDS = "basic,io,metadata,model,usage,prompt,metrics,trace_context"
TEXT_LIMIT = 1500
MAX_PAGES = 50


def env() -> dict[str, str]:
    values = {k: os.environ.get(k, "") for k in KEYS}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in KEYS and not values[key.strip()]:
                values[key.strip()] = value.strip().strip('"').strip("'")
    missing = [k for k in KEYS if not values[k]]
    if missing:
        sys.exit(f"не заданы: {', '.join(missing)}")
    return values


def parse(value: Any) -> Any:
    """input/output v2 отдаёт строкой: JSON разбираем, остальное оставляем как есть."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def cut(value: Any, limit: int = TEXT_LIMIT) -> Any:
    """Сократить длинные строки в любом JSON, сохранив структуру."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"… [+{len(value) - limit}]"
    if isinstance(value, list):
        return [cut(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: cut(v, limit) for k, v in value.items()}
    return value


def step_of(obs: dict[str, Any]) -> str:
    meta = parse(obs.get("metadata"))
    return str(meta.get("step", "")) if isinstance(meta, dict) else ""


def wanted(obs: dict[str, Any], steps: list[str]) -> bool:
    if not steps:
        return True
    text = f"{step_of(obs)} {obs.get('name', '')}".lower()
    return any(s in text for s in steps)


def fetch(client: httpx.Client, since: datetime) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "fields": FIELDS,
        "expandMetadata": "step,run_id",
        "limit": 1000,
        "fromStartTime": since.isoformat().replace("+00:00", "Z"),
    }
    items: list[dict[str, Any]] = []
    for _ in range(MAX_PAGES):
        response = client.get("/api/public/v2/observations", params=params)
        if response.status_code >= 400:
            sys.exit(f"Langfuse ответил {response.status_code}: {response.text[:500]}")
        body = response.json()
        items += body.get("data", [])
        cursor = (body.get("meta") or {}).get("cursor")
        if not cursor:
            break
        params["cursor"] = cursor
    return items


def row(obs: dict[str, Any]) -> dict[str, Any]:
    return {
        "start": obs.get("startTime"),
        "type": obs.get("type"),
        "name": obs.get("name"),
        "step": step_of(obs),
        "model": obs.get("model"),
        "level": obs.get("level"),
        "status": obs.get("statusMessage"),
        "prompt": {"name": obs.get("promptName"), "version": obs.get("promptVersion")},
        "usage": obs.get("usageDetails"),
        "cost": obs.get("totalCost") or obs.get("costDetails"),
        "latency_s": obs.get("latency"),
        "metadata": cut(parse(obs.get("metadata")), 300),
        "input": cut(parse(obs.get("input"))),
        "output": cut(parse(obs.get("output"))),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Последние запуски из Langfuse")
    parser.add_argument("--traces", type=int, default=3, help="сколько последних трейсов")
    parser.add_argument("--hours", type=float, default=24, help="за сколько последних часов")
    parser.add_argument(
        "--steps", default="plan,agent,slide", help="фильтр по шагу/имени, через запятую; '' — все"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "out" / "langfuse_dump.json")
    args = parser.parse_args()
    steps = [s.strip().lower() for s in args.steps.split(",") if s.strip()]

    cfg = env()
    client = httpx.Client(
        base_url=cfg["LANGFUSE_HOST"].rstrip("/"),
        auth=(cfg["LANGFUSE_PUBLIC_KEY"], cfg["LANGFUSE_SECRET_KEY"]),
        timeout=120,
    )
    observations = fetch(client, datetime.now(UTC) - timedelta(hours=args.hours))
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for obs in observations:
        by_trace[str(obs.get("traceId"))].append(obs)
    latest = sorted(
        by_trace.items(), key=lambda kv: max(o.get("startTime") or "" for o in kv[1]), reverse=True
    )[: args.traces]

    result: list[dict[str, Any]] = []
    shown = 0
    for trace_id, items in latest:
        items.sort(key=lambda o: o.get("startTime") or "")
        errors = [o for o in items if o.get("level") == "ERROR"]
        rows = [row(o) for o in items if wanted(o, steps) or o in errors]
        shown += len(rows)
        result.append(
            {
                "trace_id": trace_id,
                "trace_name": items[0].get("traceName"),
                "first": items[0].get("startTime"),
                "last": items[-1].get("startTime"),
                "observations_total": len(items),
                "errors_total": len(errors),
                "steps": sorted({step_of(o) for o in items if step_of(o)}),
                "observations": rows,
            }
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"вызовов за {args.hours:g} ч: {len(observations)}, трейсов: {len(by_trace)}; "
        f"в файле трейсов {len(result)}, вызовов {shown} → {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
