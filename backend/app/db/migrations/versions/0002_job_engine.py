"""jobs.engine: режим Core Engine задачи — граф LangGraph (graph) или Deep Agent (agent)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column("engine", sa.String(length=8), server_default="graph", nullable=False),
    )
    op.create_check_constraint(op.f("ck_jobs_engine"), "jobs", "engine IN ('graph', 'agent')")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_jobs_engine"), "jobs", type_="check")
    op.drop_column("jobs", "engine")
