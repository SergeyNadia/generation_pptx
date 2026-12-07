"""Нагрузочный и «долгий» тест backend (этап 12).

    python scripts/load_test.py --base-url http://localhost:8000 --users 10 --jobs 3
    python scripts/load_test.py --base-url http://localhost:8000 --users 4 --duration 1800

Каждый виртуальный пользователь регистрируется, входит и отправляет запросы сценария 1
(генерация), ждёт завершения задачи опросом `GET /jobs/{id}`, затем читает список
презентаций и ссылки на превью. С `--duration` пользователи повторяют цикл до конца срока
(долгий тест: ищем утечки, деградацию времени ответа и зависшие задачи).

Рассчитан на стенд в режиме `LLM_PROVIDER_MODE=fake`: на настоящих моделях каждая задача
тратит бюджет. Итог — сводка в stdout и JSON (`--out`); код выхода 1, если превышены
пороги (`--max-error-rate`, `--max-p95-s`) или задача не завершилась за `--job-timeout`.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

TERMINAL = {"succeeded", "failed", "needs_input", "cancelled"}


@dataclass
class Stats:
    requests: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    latency: dict[str, list[float]] = field(default_factory=dict)
    job_seconds: list[float] = field(default_factory=list)
    job_status: Counter[str] = field(default_factory=Counter)
    timeline: list[tuple[float, float]] = field(default_factory=list)  # (момент, время задачи)

    def record(self, name: str, seconds: float, ok: bool, detail: str = "") -> None:
        self.requests[name] += 1
        self.latency.setdefault(name, []).append(seconds)
        if not ok:
            self.errors[f"{name}: {detail}"[:120]] += 1


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


@dataclass(frozen=True)
class Config:
    base_url: str
    users: int
    jobs: int
    duration_s: float
    job_timeout_s: float
    poll_s: float
    text: str


class VirtualUser:
    def __init__(self, client: httpx.AsyncClient, stats: Stats, config: Config) -> None:
        self.client = client
        self.stats = stats
        self.config = config
        self.headers: dict[str, str] = {}

    async def call(self, name: str, method: str, url: str, **kwargs: Any) -> httpx.Response | None:
        started = time.monotonic()
        try:
            response = await self.client.request(method, url, headers=self.headers, **kwargs)
        except httpx.HTTPError as error:
            self.stats.record(name, time.monotonic() - started, False, type(error).__name__)
            return None
        ok = response.status_code < 400
        self.stats.record(name, time.monotonic() - started, ok, str(response.status_code))
        return response

    async def login(self) -> bool:
        credentials = {"login": f"load-{uuid.uuid4().hex[:12]}", "password": "load-test-password"}
        await self.call("register", "POST", "/auth/register", json=credentials)
        response = await self.call("login", "POST", "/auth/login", json=credentials)
        if response is None or response.status_code != 200:
            return False
        self.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
        return True

    async def one_job(self, started_at: float) -> None:
        begin = time.monotonic()
        response = await self.call("submit", "POST", "/jobs", data={"text": self.config.text})
        if response is None or response.status_code != 201:
            self.stats.job_status["submit_failed"] += 1
            return
        job_id = response.json()["id"]
        status = response.json()["status"]
        while status not in TERMINAL:
            if time.monotonic() - begin > self.config.job_timeout_s:
                status = "timeout"
                break
            await asyncio.sleep(self.config.poll_s)
            polled = await self.call("poll", "GET", f"/jobs/{job_id}")
            if polled is not None and polled.status_code == 200:
                status = polled.json()["status"]
        elapsed = time.monotonic() - begin
        self.stats.job_status[status] += 1
        self.stats.job_seconds.append(elapsed)
        self.stats.timeline.append((time.monotonic() - started_at, elapsed))
        if status == "succeeded":
            listing = await self.call("presentations", "GET", "/presentations")
            if listing is not None and listing.status_code == 200 and listing.json():
                version = listing.json()[0].get("current_version_id")
                if version:
                    await self.call("previews", "GET", f"/versions/{version}/previews")

    async def run(self, started_at: float) -> None:
        if not await self.login():
            return
        deadline = started_at + self.config.duration_s
        done = 0
        while done < self.config.jobs or time.monotonic() < deadline:
            await self.one_job(started_at)
            done += 1


async def run(config: Config) -> tuple[Stats, float]:
    stats = Stats()
    limits = httpx.Limits(max_connections=config.users * 2, max_keepalive_connections=config.users)
    async with httpx.AsyncClient(base_url=config.base_url, timeout=60, limits=limits) as client:
        started = time.monotonic()
        users = [VirtualUser(client, stats, config) for _ in range(config.users)]
        await asyncio.gather(*(user.run(started) for user in users))
        return stats, time.monotonic() - started


def summarize(stats: Stats, wall_s: float) -> dict[str, Any]:
    total = sum(stats.requests.values())
    failed = sum(stats.errors.values())
    endpoints = {
        name: {
            "count": len(values),
            "p50_s": round(statistics.median(values), 4),
            "p95_s": round(percentile(values, 0.95), 4),
            "max_s": round(max(values), 4),
        }
        for name, values in sorted(stats.latency.items())
    }
    # деградация в долгом тесте: среднее время задачи в первой и последней трети прогона
    thirds: dict[str, float] = {}
    if len(stats.timeline) >= 6:
        ordered = sorted(stats.timeline)
        third = len(ordered) // 3
        thirds = {
            "first_third_job_s": round(statistics.mean(t for _, t in ordered[:third]), 4),
            "last_third_job_s": round(statistics.mean(t for _, t in ordered[-third:]), 4),
        }
    return {
        "wall_s": round(wall_s, 2),
        "requests": total,
        "errors": failed,
        "error_rate": round(failed / total, 4) if total else 0.0,
        "jobs": dict(stats.job_status),
        "jobs_per_min": round(len(stats.job_seconds) / wall_s * 60, 2) if wall_s else 0.0,
        "job_p50_s": round(statistics.median(stats.job_seconds), 3) if stats.job_seconds else 0.0,
        "job_p95_s": round(percentile(stats.job_seconds, 0.95), 3),
        "endpoints": endpoints,
        "error_samples": dict(stats.errors.most_common(10)),
        **thirds,
    }


def problems(summary: dict[str, Any], max_error_rate: float, max_p95_s: float) -> list[str]:
    found = []
    if summary["error_rate"] > max_error_rate:
        found.append(f"доля ошибок {summary['error_rate']} > {max_error_rate}")
    bad_jobs = {k: v for k, v in summary["jobs"].items() if k != "succeeded"}
    if bad_jobs:
        found.append(f"задачи не завершились успешно: {bad_jobs}")
    for name, data in summary["endpoints"].items():
        if name != "submit" and data["p95_s"] > max_p95_s:  # submit включает антивирус и роутер
            found.append(f"{name}: p95 {data['p95_s']} с > {max_p95_s} с")
    first, last = summary.get("first_third_job_s"), summary.get("last_third_job_s")
    if first and last and last > max(first * 3, first + 2):
        found.append(f"время задачи выросло к концу прогона: {first} → {last} с")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python scripts/load_test.py")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--users", type=int, default=5)
    parser.add_argument("--jobs", type=int, default=2, help="задач на пользователя (минимум)")
    parser.add_argument("--duration", type=float, default=0, help="долгий тест: секунд нагрузки")
    parser.add_argument("--job-timeout", type=float, default=120)
    parser.add_argument("--poll", type=float, default=0.5)
    parser.add_argument(
        "--text", default="Сделай презентацию на 3 слайда про нагрузочное тестирование"
    )
    parser.add_argument("--max-error-rate", type=float, default=0.0)
    parser.add_argument("--max-p95-s", type=float, default=2.0)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    config = Config(
        args.base_url, args.users, args.jobs, args.duration, args.job_timeout, args.poll, args.text
    )
    stats, wall = asyncio.run(run(config))
    summary = summarize(stats, wall)
    found = problems(summary, args.max_error_rate, args.max_p95_s)
    summary["problems"] = found
    summary["config"] = asdict(config)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    for problem in found:
        print(f"ПРОБЛЕМА: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
