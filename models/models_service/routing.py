"""Балансировщик моделей внутри models (карта уровня 1, блок 9).

Два уровня балансировки:
1. Реплики models за nginx `models-lb` (least_conn) — масштабирование CPU-нагрузки (ColBERT, BM25).
2. Внутри реплики — деплойменты роли: `DeploymentPool` выбирает наименее занятый деплоймент
   (меньше запросов в работе; при равенстве — взвешенный круговой порядок), а при 429, 5xx,
   таймауте или сетевой ошибке ставит деплоймент на паузу (cooldown, растёт вдвое до предела)
   и сразу переходит к следующему. Ошибки 4xx запроса (кроме 429) не переключают деплоймент:
   тот же запрос сломается и у другого провайдера.
"""

import itertools
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeVar

from models_service.provider import ProviderError, ProviderTimeoutError, RateLimitedError
from models_service.roles import RoleConfig

T = TypeVar("T")


@dataclass
class DeploymentState:
    role: RoleConfig
    in_flight: int = 0
    failures: int = 0
    cooldown_until: float = 0.0
    calls: int = 0
    errors: int = 0

    def status(self, now: float) -> str:
        if self.cooldown_until > now:
            return f"cooldown {self.cooldown_until - now:.0f}s"
        return "ok"


class NoDeploymentError(ProviderError):
    code = "provider_unavailable"
    http_status = 503


def switches_deployment(error: ProviderError) -> bool:
    """Ошибка, после которой есть смысл попробовать другой деплоймент."""
    if isinstance(error, RateLimitedError | ProviderTimeoutError):
        return True
    return error.status is None or error.status >= 500 or error.status == 429


class DeploymentPool:
    def __init__(
        self,
        deployments: list[RoleConfig],
        *,
        cooldown_s: float = 15.0,
        max_cooldown_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not deployments:
            raise ValueError("у роли нет деплойментов")
        self.states = [DeploymentState(d) for d in deployments]
        self.cooldown_s = cooldown_s
        self.max_cooldown_s = max_cooldown_s
        self.clock = clock
        # взвешенный круговой порядок: деплоймент с весом 3 встречается трижды
        ring = [i for i, s in enumerate(self.states) for _ in range(s.role.weight)]
        self._ring = itertools.cycle(ring or [0])

    @property
    def primary(self) -> RoleConfig:
        return self.states[0].role

    def order(self) -> list[DeploymentState]:
        """Порядок попыток: доступные по занятости (и кругу весов), затем те, что на паузе."""
        now = self.clock()
        start = next(self._ring)
        rotated = self.states[start:] + self.states[:start]
        ready = [s for s in rotated if s.cooldown_until <= now]
        paused = sorted(
            (s for s in rotated if s.cooldown_until > now), key=lambda s: s.cooldown_until
        )
        ready.sort(key=lambda s: s.in_flight)  # sort устойчивая: при равенстве — порядок круга
        return ready + paused

    @contextmanager
    def _slot(self, state: DeploymentState) -> Iterator[None]:
        state.in_flight += 1
        state.calls += 1
        try:
            yield
        finally:
            state.in_flight -= 1

    async def call(self, attempt: Callable[[RoleConfig], Awaitable[T]]) -> T:
        last: ProviderError | None = None
        for state in self.order():
            with self._slot(state):
                try:
                    result = await attempt(state.role)
                except ProviderError as error:
                    state.errors += 1
                    if not switches_deployment(error):
                        raise
                    self._pause(state)
                    last = error
                    continue
            state.failures = 0
            state.cooldown_until = 0.0
            return result
        if last is not None and len(self.states) == 1:
            raise last
        raise NoDeploymentError(
            f"все деплойменты роли недоступны: {last}" if last else "нет деплойментов"
        )

    def _pause(self, state: DeploymentState) -> None:
        state.failures += 1
        pause = min(self.cooldown_s * 2 ** (state.failures - 1), self.max_cooldown_s)
        state.cooldown_until = self.clock() + pause

    def snapshot(self) -> list[dict[str, object]]:
        now = self.clock()
        return [
            {
                "deployment": s.role.deployment,
                "model": s.role.model,
                "in_flight": s.in_flight,
                "calls": s.calls,
                "errors": s.errors,
                "status": s.status(now),
            }
            for s in self.states
        ]
