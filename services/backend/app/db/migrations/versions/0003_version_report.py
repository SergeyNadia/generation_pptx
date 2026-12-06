"""presentation_versions: число PNG-превью и замечания проверок (этап 9)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "presentation_versions",
        sa.Column("preview_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "presentation_versions",
        sa.Column(
            "warnings", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("presentation_versions", "warnings")
    op.drop_column("presentation_versions", "preview_count")
