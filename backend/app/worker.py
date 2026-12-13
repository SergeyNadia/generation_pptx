"""Воркер задач (замечание преподавателя, п. 5): `python -m app.worker`.

Тот же образ, что и backend, но без HTTP API: читает очередь Redis Streams и передаёт задачи
в llm (Core Engine, POST /v1/jobs, JWT с iss=worker), а по событиям ответа пишет итог в базу
app (версии, slide_sources, документы, статус). Реплик воркера может быть сколько угодно
(WORKER_REPLICAS в compose), в каждой — JOB_WORKERS потоков.

Остановка (SIGTERM от docker compose stop): новые сообщения не берутся, задачи в работе
доделываются; не успевшие — без ACK, их заберёт другой воркер, а llm продолжит граф с чекпоинта.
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
    executor = container.executor(retry_transient=True)  # llm занят — повтор, а не failed
    worker = Worker(
        resources.queue,
        executor.run,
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
    close = getattr(container.llm, "close", None)
    if callable(close):
        close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
