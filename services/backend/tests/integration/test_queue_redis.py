"""Очередь задач и общий лимит входа на настоящем Redis (замечание п. 5).

Проверяется: задача ставится в поток и выполняется воркером с ACK только после конечного
статуса; упавший воркер — сообщение забирает другой (XAUTOCLAIM) и задача продолжается;
лишние попытки — в dead-letter и failed; переполнение очереди — QueueFullError; лимит
попыток входа общий для реплик backend.
"""

import threading
import time
import uuid
from typing import Any

import pytest
import redis
from app.core.queue import DEAD, STREAM, QueuedJob, QueueFullError, RedisJobQueue, Worker
from app.security.ratelimit import RedisRateLimiter

pytestmark = pytest.mark.integration


def queue(url: str, **kwargs: Any) -> RedisJobQueue:
    q = RedisJobQueue(redis.Redis.from_url(url), **kwargs)
    q.ensure_group()
    return q


def worker(q: RedisJobQueue, run: Any, failed: list[str] | None = None, name: str = "w1") -> Worker:
    def fail(job: QueuedJob, reason: str) -> None:
        if failed is not None:
            failed.append(f"{job.job_id}:{reason}")

    return Worker(q, run, fail, consumer=name, concurrency=2, block_ms=200)


def test_job_is_executed_and_acked(redis_url: str) -> None:
    q = queue(redis_url)
    done: list[tuple[str, uuid.UUID]] = []
    job_id = uuid.uuid4()
    q.submit("alice", job_id)
    assert q.depth() == 1
    w = worker(q, lambda owner, job: done.append((owner, job)))
    assert w.step() is True
    w.stop()
    assert done == [("alice", job_id)]
    assert q.redis.xpending(STREAM, "workers")["pending"] == 0
    assert q.depth() == 0
    assert w.step() is False  # очередь пуста


def test_crashed_worker_message_is_reclaimed(redis_url: str) -> None:
    """Воркер взял задачу и упал без ACK: другой забирает её после visibility."""
    q = queue(redis_url, visibility_s=0)
    job_id = uuid.uuid4()
    q.submit("alice", job_id)
    taken = q.read("crashed", block_ms=200)
    assert taken is not None
    assert taken.job_id == job_id
    time.sleep(0.05)
    done: list[uuid.UUID] = []
    w = worker(q, lambda owner, job: done.append(job), name="healthy")
    assert w.step() is True
    w.stop()
    assert done == [job_id]
    assert q.redis.xpending(STREAM, "workers")["pending"] == 0


def test_failing_job_goes_to_dead_letter(redis_url: str) -> None:
    q = queue(redis_url, visibility_s=0, max_deliveries=2)
    job_id = uuid.uuid4()
    q.submit("alice", job_id)

    def crash(owner: str, job: uuid.UUID) -> None:
        raise RuntimeError("воркер упал посреди задачи")

    failed: list[str] = []
    for attempt in range(4):
        w = worker(q, crash, failed, name=f"w{attempt}")
        w.step()
        w.stop()
        time.sleep(0.02)
    assert failed
    assert failed[0].startswith(str(job_id))
    dead = q.redis.xrange(DEAD)
    assert len(dead) == 1
    assert dead[0][1][b"job_id"].decode() == str(job_id)
    assert q.redis.xpending(STREAM, "workers")["pending"] == 0


def test_queue_full_rejects_new_jobs(redis_url: str) -> None:
    q = queue(redis_url, max_length=2)
    q.submit("alice", uuid.uuid4())
    q.submit("alice", uuid.uuid4())
    with pytest.raises(QueueFullError):
        q.submit("alice", uuid.uuid4())


def test_concurrent_workers_split_jobs_without_duplicates(redis_url: str) -> None:
    q = queue(redis_url)
    jobs = [uuid.uuid4() for _ in range(12)]
    for job in jobs:
        q.submit("alice", job)
    seen: list[uuid.UUID] = []
    lock = threading.Lock()

    def run(owner: str, job: uuid.UUID) -> None:
        time.sleep(0.01)
        with lock:
            seen.append(job)

    workers = [worker(queue(redis_url), run, name=f"w{i}") for i in range(3)]
    deadline = time.monotonic() + 10
    while len(seen) < len(jobs) and time.monotonic() < deadline:
        for w in workers:
            w.step()
    for w in workers:
        w.stop()
    assert sorted(seen) == sorted(jobs)
    assert sum(w.processed for w in workers) == len(jobs)


def test_redis_rate_limiter_is_shared_between_replicas(redis_url: str) -> None:
    now = [1000.0]
    first = RedisRateLimiter(redis.Redis.from_url(redis_url), 3, 60, clock=lambda: now[0])
    second = RedisRateLimiter(redis.Redis.from_url(redis_url), 3, 60, clock=lambda: now[0])
    for _ in range(2):
        first.hit("login:alice")
    second.hit("login:alice")
    assert first.retry_after("login:alice") > 0  # три попытки на двух репликах
    assert second.retry_after("login:bob") == 0
    now[0] += 61
    assert second.retry_after("login:alice") == 0  # окно прошло
    first.hit("login:alice")
    first.reset("login:alice")
    assert second.retry_after("login:alice") == 0
