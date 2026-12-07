"""Очередь задач (замечание преподавателя, п. 5: при большой нагрузке — очереди).

API (backend, несколько реплик за api-lb) только ставит задачу в очередь и сразу отвечает;
выполняют её воркеры (сервис worker, несколько реплик, в каждой WORKER_CONCURRENCY потоков).

Redis Streams с группой потребителей:
- POST /jobs → XADD jobs {owner_id, job_id}; при переполнении (QUEUE_MAX_LENGTH) — 503,
  задача остаётся queued и стартует позже по /jobs/{id}/resume (backpressure);
- воркер: XREADGROUP → JobRunner.run → XACK. Сообщение подтверждается только после того,
  как задача дошла до конечного статуса;
- воркер упал посреди задачи: сообщение без ACK дольше JOB_VISIBILITY_S забирает другой
  воркер (XAUTOCLAIM) и продолжает граф с последнего чекпоинта в Postgres;
- больше JOB_MAX_DELIVERIES попыток — сообщение уходит в jobs:dead, задача — failed.

Без Redis (тесты, режим C) — InlineQueue: задача выполняется сразу в том же потоке.
"""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("pptxgen.queue")

STREAM = "q:jobs"
DEAD = "q:jobs:dead"
GROUP = "workers"


class QueueFullError(Exception):
    """Очередь переполнена: задача остаётся queued, клиенту — 503 с Retry-After."""


@dataclass(frozen=True)
class QueuedJob:
    owner_id: str
    job_id: uuid.UUID
    message_id: str = ""
    deliveries: int = 1


class JobQueue(Protocol):
    def submit(self, owner_id: str, job_id: uuid.UUID) -> None: ...
    def depth(self) -> int: ...


Runner = Callable[[str, uuid.UUID], Any]


class InlineQueue:
    """Без очереди: задача выполняется сразу (тесты API, режим C, e2e в одном процессе)."""

    def __init__(self, run: Runner) -> None:
        self.run = run
        self.results: list[Any] = []

    def submit(self, owner_id: str, job_id: uuid.UUID) -> None:
        self.results.append(self.run(owner_id, job_id))

    def depth(self) -> int:
        return 0


class ThreadQueue:
    """Пул потоков в процессе (e2e-backend, один экземпляр без Redis)."""

    def __init__(self, run: Runner, workers: int = 2) -> None:
        self.run = run
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")
        self.futures: list[Future[Any]] = []

    def submit(self, owner_id: str, job_id: uuid.UUID) -> None:
        self.futures.append(self.pool.submit(self.run, owner_id, job_id))

    def depth(self) -> int:
        return sum(1 for f in self.futures if not f.done())

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


class RedisJobQueue:
    def __init__(
        self,
        client: Any,
        *,
        max_length: int = 1000,
        visibility_s: int = 900,
        max_deliveries: int = 3,
    ) -> None:
        self.redis = client
        self.max_length = max_length
        self.visibility_ms = visibility_s * 1000
        self.max_deliveries = max_deliveries

    @classmethod
    def from_url(cls, url: str, **kwargs: Any) -> "RedisJobQueue":
        import redis

        client = redis.Redis.from_url(
            url, socket_timeout=10, socket_connect_timeout=5, health_check_interval=30
        )
        return cls(client, **kwargs)

    def ensure_group(self) -> None:
        import redis

        try:
            self.redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    def submit(self, owner_id: str, job_id: uuid.UUID) -> None:
        if self.depth() >= self.max_length:
            raise QueueFullError(f"в очереди {self.max_length} задач")
        self.redis.xadd(STREAM, {"owner_id": owner_id, "job_id": str(job_id)})

    def depth(self) -> int:
        """Ещё не взятые воркерами задачи (lag группы); до создания группы — длина потока."""
        try:
            groups = self.redis.xinfo_groups(STREAM)
        except Exception:
            return 0
        for group in groups:
            name = group.get("name") or group.get(b"name")
            if name in (GROUP, GROUP.encode()):
                lag = group.get("lag", group.get(b"lag"))
                if lag is not None:
                    return int(lag)
        return int(self.redis.xlen(STREAM))

    def ping(self) -> None:
        self.redis.ping()

    # ---------------------------------------------------------------- сторона воркера

    def claim(self, consumer: str) -> QueuedJob | None:
        """Зависшее сообщение другого воркера (без ACK дольше visibility) или None."""
        reply = self.redis.xautoclaim(
            STREAM, GROUP, consumer, min_idle_time=self.visibility_ms, start_id="0-0", count=1
        )
        messages = reply[1] if len(reply) > 1 else []
        for message_id, fields in messages:
            if fields is None:  # сообщение удалено из потока
                continue
            return self._job(message_id, fields, self._deliveries(message_id))
        return None

    def read(self, consumer: str, block_ms: int = 5000) -> QueuedJob | None:
        reply = self.redis.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=1, block=block_ms)
        for _stream, messages in reply or []:
            for message_id, fields in messages:
                return self._job(message_id, fields, 1)
        return None

    def ack(self, job: QueuedJob) -> None:
        self.redis.xack(STREAM, GROUP, job.message_id)
        self.redis.xdel(STREAM, job.message_id)

    def dead(self, job: QueuedJob, reason: str) -> None:
        self.redis.xadd(
            DEAD, {"owner_id": job.owner_id, "job_id": str(job.job_id), "reason": reason[:500]}
        )
        self.ack(job)

    def _deliveries(self, message_id: Any) -> int:
        pending = self.redis.xpending_range(STREAM, GROUP, min=message_id, max=message_id, count=1)
        if not pending:
            return 1
        item = pending[0]
        return int(item.get("times_delivered", item.get(b"times_delivered", 1)))

    @staticmethod
    def _job(message_id: Any, fields: dict[Any, Any], deliveries: int) -> QueuedJob:
        def field(name: str) -> str:
            value = fields.get(name, fields.get(name.encode(), b""))
            return value.decode() if isinstance(value, bytes) else str(value)

        mid = message_id.decode() if isinstance(message_id, bytes) else str(message_id)
        return QueuedJob(field("owner_id"), uuid.UUID(field("job_id")), mid, deliveries)


class Worker:
    """Цикл воркера: зависшие сообщения, затем новые; задача — в пуле потоков."""

    def __init__(
        self,
        queue: RedisJobQueue,
        run: Runner,
        fail: Callable[[QueuedJob, str], None],
        *,
        consumer: str,
        concurrency: int = 2,
        block_ms: int = 5000,
    ) -> None:
        self.queue = queue
        self.run = run
        self.fail = fail
        self.consumer = consumer
        self.slots = threading.BoundedSemaphore(concurrency)
        self.pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="worker")
        self.block_ms = block_ms
        self.stopping = threading.Event()
        self.processed = 0

    def step(self) -> bool:
        """Взять и запустить одно сообщение; False — очередь пуста."""
        if not self.slots.acquire(timeout=1):
            return True
        try:
            job = self.queue.claim(self.consumer) or self.queue.read(self.consumer, self.block_ms)
        except Exception:
            self.slots.release()
            raise
        if job is None:
            self.slots.release()
            return False
        self.pool.submit(self._execute, job)
        return True

    def _execute(self, job: QueuedJob) -> None:
        try:
            if job.deliveries > self.queue.max_deliveries:
                reason = f"задача не завершилась за {self.queue.max_deliveries} попытки"
                log.error("задача %s: %s", job.job_id, reason)
                self.fail(job, reason)
                self.queue.dead(job, reason)
                return
            self.run(job.owner_id, job.job_id)
            self.queue.ack(job)  # только после конечного статуса задачи
            self.processed += 1
        except Exception:
            # без ACK: сообщение заберёт другой воркер после JOB_VISIBILITY_S
            log.exception("задача %s: воркер не довёл её до конца", job.job_id)
        finally:
            self.slots.release()

    def serve(self) -> None:
        self.queue.ensure_group()
        log.info("воркер %s слушает очередь %s", self.consumer, STREAM)
        while not self.stopping.is_set():
            try:
                self.step()
            except Exception as error:  # Redis перезапускается — ждём и пробуем снова
                log.warning("очередь недоступна: %s", type(error).__name__)
                time.sleep(2)
        self.pool.shutdown(wait=True)

    def stop(self, wait: bool = True) -> None:
        """Перестать брать новые сообщения и дождаться задач в работе."""
        self.stopping.set()
        self.pool.shutdown(wait=wait)
