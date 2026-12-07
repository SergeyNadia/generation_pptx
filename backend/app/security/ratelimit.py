"""Ограничение попыток входа (перебор паролей, OWASP A07): скользящее окно в памяти процесса.

Ключи — логин и адрес клиента по отдельности: перебор одного логина с разных адресов и
многих логинов с одного адреса упираются в лимит. Успешный вход сбрасывает счётчик логина.
RateLimiter — память процесса (тесты, один экземпляр). RedisRateLimiter — общий для всех
реплик backend за api-lb (замечание п. 5): окно — отсортированное множество в Redis.
"""

import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol


class Limiter(Protocol):
    def retry_after(self, *keys: str) -> int: ...
    def hit(self, *keys: str) -> None: ...
    def reset(self, key: str) -> None: ...


class RateLimiter:
    def __init__(
        self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self.window_s:
            hits.popleft()
        return hits

    def retry_after(self, *keys: str) -> int:
        """0 — можно; иначе секунд до освобождения места в окне (по самому занятому ключу)."""
        now = self.clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                hits = self._trim(key, now)
                if len(hits) >= self.limit:
                    wait = max(wait, self.window_s - (now - hits[0]))
            if len(self._hits) > 100_000:  # не даём словарю расти без конца
                for key in [k for k, v in self._hits.items() if not v]:
                    del self._hits[key]
        return int(wait) + 1 if wait > 0 else 0

    def hit(self, *keys: str) -> None:
        now = self.clock()
        with self._lock:
            for key in keys:
                self._trim(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


class RedisRateLimiter:
    """Скользящее окно в Redis: ZSET на ключ, метки времени — score. Ключи rl:* (ACL backend)."""

    def __init__(
        self,
        client: Any,
        limit: int,
        window_s: float,
        clock: Callable[[], float] = time.time,
        prefix: str = "rl:login:",
    ) -> None:
        self.redis = client
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self.prefix = prefix

    def retry_after(self, *keys: str) -> int:
        now = self.clock()
        wait = 0.0
        pipe = self.redis.pipeline()
        for key in keys:
            pipe.zremrangebyscore(self.prefix + key, 0, now - self.window_s)
            pipe.zrange(self.prefix + key, 0, 0, withscores=True)
            pipe.zcard(self.prefix + key)
        replies = pipe.execute()
        for index in range(len(keys)):
            oldest, count = replies[index * 3 + 1], replies[index * 3 + 2]
            if int(count) >= self.limit and oldest:
                wait = max(wait, self.window_s - (now - float(oldest[0][1])))
        return int(wait) + 1 if wait > 0 else 0

    def hit(self, *keys: str) -> None:
        now = self.clock()
        pipe = self.redis.pipeline()
        for key in keys:
            pipe.zadd(self.prefix + key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
            pipe.expire(self.prefix + key, int(self.window_s) + 1)
        pipe.execute()

    def reset(self, key: str) -> None:
        self.redis.delete(self.prefix + key)
