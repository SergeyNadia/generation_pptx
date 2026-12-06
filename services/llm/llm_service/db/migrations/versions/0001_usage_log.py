"""usage_log: учёт каждого вызова модели и инструмента

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "usage_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=255), server_default="", nullable=False),
        sa.Column("endpoint", sa.String(length=32), nullable=False),
        sa.Column("tokens_in", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tokens_out", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "cost_usd", sa.Numeric(precision=14, scale=8), server_default="0", nullable=False
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "role IN ('orchestrator', 'slide-writer', 'embeddings', 'judge')",
            name=op.f("ck_usage_log_role"),
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'error', 'budget_exceeded', 'timeout', 'rate_limited')",
            name=op.f("ck_usage_log_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_log")),
    )
    op.create_index(op.f("ix_usage_log_owner_id"), "usage_log", ["owner_id"])
    op.create_index(op.f("ix_usage_log_run_id"), "usage_log", ["run_id"])


def downgrade() -> None:
    op.drop_table("usage_log")
