"""Учёт расхода в базе llm (usage_log) — источник истины по токенам и стоимости.

Бюджет запуска: до вызова модели llm суммирует cost_usd по run_id и отказывает,
если сумма уже достигла лимита (раздел 4.2). Отказ тоже пишется в журнал.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from pptxgen_contracts.llm_api import UsageSummary
from sqlalchemy import Engine, case, func, select
from sqlalchemy.orm import Session, sessionmaker

from llm_service.db.models import UsageLog


@dataclass(frozen=True)
class UsageEntry:
    run_id: str
    owner_id: str
    role: str
    model: str
    endpoint: str
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    status: str
    latency_ms: int
    error: str | None = None


class UsageStore:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    def _session(self) -> Session:
        return self._sessions()

    def spent(self, run_id: str, owner_id: str) -> Decimal:
        with self._session() as s:
            total = s.scalar(
                select(func.coalesce(func.sum(UsageLog.cost_usd), 0)).where(
                    UsageLog.run_id == run_id, UsageLog.owner_id == owner_id
                )
            )
            return Decimal(total or 0)

    def record(self, entry: UsageEntry) -> uuid.UUID:
        with self._session() as s, s.begin():
            row = UsageLog(
                run_id=entry.run_id,
                owner_id=entry.owner_id,
                role=entry.role,
                model=entry.model[:255],
                endpoint=entry.endpoint,
                tokens_in=entry.tokens_in,
                tokens_out=entry.tokens_out,
                cost_usd=entry.cost_usd,
                status=entry.status,
                latency_ms=entry.latency_ms,
                error=(entry.error or None) and entry.error[:1000],
            )
            s.add(row)
            s.flush()
            return row.id

    def summary(self, run_id: str, owner_id: str) -> UsageSummary:
        with self._session() as s:
            row = s.execute(
                select(
                    func.count(UsageLog.id),
                    func.coalesce(func.sum(UsageLog.tokens_in), 0),
                    func.coalesce(func.sum(UsageLog.tokens_out), 0),
                    func.coalesce(func.sum(UsageLog.cost_usd), 0),
                    func.coalesce(
                        func.sum(case((UsageLog.status == "budget_exceeded", 1), else_=0)), 0
                    ),
                ).where(UsageLog.run_id == run_id, UsageLog.owner_id == owner_id)
            ).one()
        return UsageSummary(
            run_id=run_id,
            calls=int(row[0]),
            tokens_in=int(row[1]),
            tokens_out=int(row[2]),
            cost_usd=Decimal(row[3]),
            budget_exceeded_calls=int(row[4]),
        )


class MemoryUsageStore:
    """Тот же интерфейс в памяти — для юнит-тестов llm без Postgres."""

    def __init__(self) -> None:
        self.entries: list[UsageEntry] = []

    def spent(self, run_id: str, owner_id: str) -> Decimal:
        return sum(
            (e.cost_usd for e in self.entries if (e.run_id, e.owner_id) == (run_id, owner_id)),
            Decimal(0),
        )

    def record(self, entry: UsageEntry) -> uuid.UUID:
        self.entries.append(entry)
        return uuid.uuid4()

    def summary(self, run_id: str, owner_id: str) -> UsageSummary:
        own = [e for e in self.entries if (e.run_id, e.owner_id) == (run_id, owner_id)]
        return UsageSummary(
            run_id=run_id,
            calls=len(own),
            tokens_in=sum(e.tokens_in for e in own),
            tokens_out=sum(e.tokens_out for e in own),
            cost_usd=sum((e.cost_usd for e in own), Decimal(0)),
            budget_exceeded_calls=sum(e.status == "budget_exceeded" for e in own),
        )
