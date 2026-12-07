"""Этап 12: нагрузочный и долгий тест на backend в режиме fake (фоновые задачи как в prod).

Сервер — `scripts/e2e_backend.py` (порты в памяти, фейковые модели, пул JOB_WORKERS=2) под
uvicorn в отдельном потоке; нагрузка — `scripts/load_test.py`, тот же код, что для стенда.
"""

import asyncio
import importlib.util
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[2]


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


load_test = load("load_test")
e2e_backend = load("e2e_backend")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    port = free_port()
    config = uvicorn.Config(
        e2e_backend.build(port), host="127.0.0.1", port=port, log_level="warning"
    )
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not instance.started:
        assert time.monotonic() < deadline, "сервер не стартовал"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(10)


def config(base_url: str, users: int, jobs: int, duration: float = 0) -> object:
    return load_test.Config(
        base_url, users, jobs, duration, job_timeout_s=60, poll_s=0.05,
        text="Сделай презентацию на 3 слайда про нагрузку",
    )  # fmt: skip


def test_load_parallel_users(server: str) -> None:
    stats, wall = asyncio.run(load_test.run(config(server, users=12, jobs=3)))
    summary = load_test.summarize(stats, wall)
    assert summary["jobs"] == {"succeeded": 36}, summary
    assert summary["errors"] == 0, summary["error_samples"]
    assert load_test.problems(summary, max_error_rate=0, max_p95_s=2.0) == []
    assert summary["endpoints"]["previews"]["count"] == 36


def rss_kb() -> int | None:
    status = Path("/proc/self/status")
    if not status.exists():
        return None
    for line in status.read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return None


def test_soak_no_leaks_or_degradation(server: str) -> None:
    """Долгий тест (сокращённый для CI): 12 с непрерывной нагрузки.

    Число потоков не растёт (пул задач фиксирован), память растёт ограниченно (хранилище
    в памяти копит презентации — это ожидаемо, поэтому порог щедрый), время задачи к концу
    прогона не деградирует. Полный прогон — `make load-test ARGS="--duration 1800"` на стенде.
    """
    asyncio.run(load_test.run(config(server, users=4, jobs=1)))  # прогрев
    threads_before, rss_before = threading.active_count(), rss_kb()
    stats, wall = asyncio.run(load_test.run(config(server, users=4, jobs=1, duration=12)))
    summary = load_test.summarize(stats, wall)
    assert summary["errors"] == 0, summary["error_samples"]
    assert set(summary["jobs"]) == {"succeeded"}
    assert sum(summary["jobs"].values()) >= 20
    assert load_test.problems(summary, max_error_rate=0, max_p95_s=2.0) == []
    time.sleep(0.5)
    assert threading.active_count() <= threads_before + 2
    if rss_before is not None:
        grown_mb = ((rss_kb() or 0) - rss_before) / 1024
        assert grown_mb < 300, f"память выросла на {grown_mb:.0f} МБ"


def test_problems_detects_failures() -> None:
    summary = {
        "error_rate": 0.1,
        "jobs": {"succeeded": 5, "timeout": 1},
        "endpoints": {"poll": {"p95_s": 3.0}, "submit": {"p95_s": 9.0}},
        "first_third_job_s": 1.0,
        "last_third_job_s": 5.0,
    }
    found = load_test.problems(summary, max_error_rate=0.0, max_p95_s=2.0)
    assert len(found) == 4  # ошибки, зависшая задача, p95 опроса, деградация; submit не считается


def test_percentile() -> None:
    assert load_test.percentile([], 0.95) == 0.0
    assert load_test.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert load_test.percentile([float(i) for i in range(100)], 0.95) == 94.0
