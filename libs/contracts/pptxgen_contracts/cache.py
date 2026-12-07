"""Кэш для сервисов (замечание п. 5): Redis в compose, память — в тестах и без Redis.

Ключи всегда с префиксом сервиса (`llm:`, `mcp:`): у каждого сервиса свой пользователь Redis,
которому ACL разрешает только свой префикс (services/redis). Кэш никогда не ломает запрос:
ошибка Redis — промах кэша и запись в журнал, а не 5xx.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Any, Protocol

log = logging.getLogger("pptxgen.cache")


class AsyncCache(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def set(self, key: str, value: bytes, ttl_s: int) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def aclose(self) -> None: ...


class MemoryCache:
    """LRU в памяти процесса с TTL. Счётчики (incr) не вытесняются."""

    def __init__(self, prefix: str = "", max_items: int = 10_000) -> None:
        self.prefix = prefix
        self.max_items = max_items
        self._items: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._counters: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self.hits = 0
        self.misses = 0

    async def get(self, key: str) -> bytes | None:
        full = self.prefix + key
        async with self._lock:
            if full in self._counters:  # счётчик читается как в Redis: GET после INCR
                return str(self._counters[full]).encode()
            item = self._items.get(full)
            if item is None or item[0] < time.monotonic():
                self._items.pop(full, None)
                self.misses += 1
                return None
            self._items.move_to_end(full)
            self.hits += 1
            return item[1]

    async def set(self, key: str, value: bytes, ttl_s: int) -> None:
        async with self._lock:
            self._items[self.prefix + key] = (time.monotonic() + ttl_s, value)
            self._items.move_to_end(self.prefix + key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)

    async def delete(self, key: str) -> None:
        async with self._lock:
            self._items.pop(self.prefix + key, None)

    async def incr(self, key: str) -> int:
        async with self._lock:
            full = self.prefix + key
            self._counters[full] = self._counters.get(full, 0) + 1
            return self._counters[full]

    async def aclose(self) -> None:
        return None


class RedisCache:
    """redis.asyncio с префиксом ключей; ошибки Redis — промах, а не исключение."""

    def __init__(self, url: str, prefix: str, client: Any = None) -> None:
        import redis.asyncio as redis

        self.prefix = prefix
        self.client = client or redis.Redis.from_url(
            url, socket_timeout=2, socket_connect_timeout=2, health_check_interval=30
        )
        self.hits = 0
        self.misses = 0

    async def get(self, key: str) -> bytes | None:
        try:
            value = await self.client.get(self.prefix + key)
        except Exception as error:
            log.warning("кэш недоступен (get): %s", type(error).__name__)
            return None
        if value is None:
            self.misses += 1
            return None
        self.hits += 1
        return value if isinstance(value, bytes) else str(value).encode()

    async def set(self, key: str, value: bytes, ttl_s: int) -> None:
        try:
            await self.client.set(self.prefix + key, value, ex=max(int(ttl_s), 1))
        except Exception as error:
            log.warning("кэш недоступен (set): %s", type(error).__name__)

    async def delete(self, key: str) -> None:
        try:
            await self.client.delete(self.prefix + key)
        except Exception as error:
            log.warning("кэш недоступен (delete): %s", type(error).__name__)

    async def incr(self, key: str) -> int:
        try:
            return int(await self.client.incr(self.prefix + key))
        except Exception as error:
            # без счётчика поколений кэш поиска считается недействительным: ключ уникален
            log.warning("кэш недоступен (incr): %s", type(error).__name__)
            return time.time_ns()

    async def ping(self) -> bool:
        try:
            return bool(await self.client.ping())
        except Exception:
            return False

    async def aclose(self) -> None:
        await self.client.aclose()


def make_cache(url: str, prefix: str) -> MemoryCache | RedisCache:
    """Пустой адрес — кэш в памяти процесса (тесты, один экземпляр без Redis)."""
    return RedisCache(url, prefix) if url else MemoryCache(prefix)
