"""Воркер задач (замечание преподавателя, п. 5): `python -m app.worker`.

Тот же образ, что и backend, но без HTTP API: читает очередь Redis Streams и выполняет задачи
(Core Engine: граф LangGraph или Deep Agent, правка, рендер и проверки). Реплик воркера может
быть сколько угодно (WORKER_REPLICAS в compose), в каждой — JOB_WORKERS потоков. Все модели,
инструменты и поиск — через mcp (JWT с iss=worker), чекпоинты — напрямую в Postgres.

Остановка (SIGTERM от docker compose stop): новые сообщения не берутся, задачи в работе
доделываются; не успевшие — без ACK, их заберёт другой воркер и продолжит с чекпоинта.
"""

import logging
import os
import signal
import socket
import sys
from datetime import UTC, datetime
from types import FrameType

from app.core.queue import QueuedJob, Worker
from app.main import production_container, startup
from app.settings import Settings

log = logging.getLogger("pptxgen.worker")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    settings.check_secrets(issues_tokens=False)  # воркер токены пользователей не выдаёт
    if not settings.redis_url.get_secret_value():
        print("REDIS_URL не задан: воркеру нечего слушать", file=sys.stderr)
        return 2
    resources = startup(settings)
    if resources.queue is None:
        raise RuntimeError("очередь не создана")
    container = production_container(settings, resources)

    def fail(job: QueuedJob, reason: str) -> None:
        container.repo.update_job(
            job.owner_id,
            job.job_id,
            status="failed",
            error=f"worker_failed: {reason}",
            finished_at=datetime.now(UTC),
        )

    consumer = f"{socket.gethostname()}-{os.getpid()}"
    worker = Worker(
        resources.queue,
        container.run_job,
        fail,
        consumer=consumer,
        concurrency=settings.job_workers,
    )

    def stop(signum: int, _: FrameType | None) -> None:
        log.info("сигнал %s: дорабатываем начатые задачи", signum)
        worker.stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    worker.serve()
    if resources.pool is not None:
        resources.pool.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
