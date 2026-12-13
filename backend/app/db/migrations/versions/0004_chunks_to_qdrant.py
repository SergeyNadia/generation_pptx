"""chunks удалена: текст чанка хранится в payload точки Qdrant (схема 3.2a); slide_sources
хранит chunk_id без внешнего ключа

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # IF EXISTS: после отката 0004 внешний ключ не восстанавливается (см. downgrade)
    op.execute(
        "ALTER TABLE slide_sources DROP CONSTRAINT IF EXISTS fk_slide_sources_chunk_id_chunks"
    )
    op.drop_table("chunks")


def downgrade() -> None:
    # Таблица возвращается пустой: тексты чанков живут в Qdrant, связь slide_sources → chunks
    # не восстанавливается (старые chunk_id в ней не найдутся).
    jsonb = postgresql.JSONB(astext_type=sa.Text())
    op.create_table(
        "chunks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("heading_path", jsonb, server_default="[]", nullable=False),
        sa.Column("pages", jsonb, server_default="[]", nullable=False),
        sa.Column("element_type", sa.String(length=32), server_default="text", nullable=False),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("token_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("text_hash", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_chunks_document_id_documents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_chunks_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chunks")),
        sa.UniqueConstraint("document_id", "ordinal", name=op.f("uq_chunks_document_id_ordinal")),
    )
    op.create_index(op.f("ix_chunks_document_id"), "chunks", ["document_id"])
    op.create_index(op.f("ix_chunks_job_id"), "chunks", ["job_id"])
    op.create_index(op.f("ix_chunks_owner_id"), "chunks", ["owner_id"])
    op.create_index(op.f("ix_chunks_text_hash"), "chunks", ["text_hash"])
