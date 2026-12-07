"""Ограничение попыток входа (перебор паролей, OWASP A07): скользящее окно в памяти процесса.

Ключи — логин и адрес клиента по отдельности: перебор одного логина с разных адресов и
многих логинов с одного адреса упираются в лимит. Успешный вход сбрасывает счётчик логина.
[Допущение] Память процесса: при нескольких репликах backend лимит — на реплику.
"""

import threading
import time
from collections import deque
from collections.abc import Callable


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
