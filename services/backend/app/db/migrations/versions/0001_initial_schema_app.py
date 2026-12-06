"""initial schema app: users, jobs, presentations, versions, documents, chunks, slide_sources

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_VERSION_FK = "fk_presentations_current_version_id_presentation_versions"


def _owner() -> sa.Column[Any]:
    return sa.Column("owner_id", sa.String(length=64), nullable=False)


def _created() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _jsonb_list(name: str) -> sa.Column[Any]:
    return sa.Column(
        name, postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("login", sa.String(length=128), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("login", name=op.f("uq_users_login")),
        sa.UniqueConstraint("owner_id", name=op.f("uq_users_owner_id")),
    )

    # Ссылка на текущую версию добавляется после таблицы версий (циклическая связь).
    op.create_table(
        "presentations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.Text(), server_default="", nullable=False),
        sa.Column("current_version_id", sa.Uuid(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _owner(),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_presentations")),
    )
    op.create_index(op.f("ix_presentations_owner_id"), "presentations", ["owner_id"])

    op.create_table(
        "jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("scenario", sa.String(length=16), nullable=True),
        sa.Column("router_outcome", sa.String(length=32), nullable=True),
        sa.Column("request_text", sa.Text(), server_default="", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("presentation_id", sa.Uuid(), nullable=True),
        sa.Column(
            "cost_usd", sa.Numeric(precision=12, scale=6), server_default="0", nullable=False
        ),
        sa.Column("tokens_in", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tokens_out", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _owner(),
        _created(),
        sa.CheckConstraint(
            "scenario IS NULL OR scenario IN ('generate', 'edit', 'from_docs')",
            name=op.f("ck_jobs_scenario"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'needs_input', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_jobs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["presentation_id"],
            ["presentations.id"],
            name=op.f("fk_jobs_presentation_id_presentations"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
        sa.UniqueConstraint("run_id", name=op.f("uq_jobs_run_id")),
    )
    op.create_index(op.f("ix_jobs_owner_id"), "jobs", ["owner_id"])

    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("media_type", sa.String(length=127), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("upload_key", sa.Text(), nullable=False),
        sa.Column("parsed_key", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="uploaded", nullable=False),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        sa.Column("language", sa.String(length=8), nullable=True),
        _owner(),
        _created(),
        sa.CheckConstraint(
            "status IN ('uploaded', 'clean', 'infected', 'parsed', 'rejected', 'indexed')",
            name=op.f("ck_documents_status"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_documents_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_documents")),
        sa.UniqueConstraint(
            "owner_id", "job_id", "sha256", name=op.f("uq_documents_owner_id_job_id_sha256")
        ),
    )
    op.create_index(op.f("ix_documents_job_id"), "documents", ["job_id"])
    op.create_index(op.f("ix_documents_owner_id"), "documents", ["owner_id"])

    op.create_table(
        "presentation_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("presentation_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("parent_version_id", sa.Uuid(), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("file_key", sa.Text(), nullable=False),
        _jsonb_list("operations"),
        sa.Column("slide_count", sa.Integer(), server_default="0", nullable=False),
        _jsonb_list("slide_hashes"),
        _owner(),
        _created(),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name=op.f("fk_presentation_versions_job_id_jobs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["parent_version_id"],
            ["presentation_versions.id"],
            name=op.f("fk_presentation_versions_parent_version_id_presentation_versions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["presentation_id"],
            ["presentations.id"],
            name=op.f("fk_presentation_versions_presentation_id_presentations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_presentation_versions")),
        sa.UniqueConstraint(
            "presentation_id",
            "version_no",
            name=op.f("uq_presentation_versions_presentation_id_version_no"),
        ),
    )
    op.create_index(
        op.f("ix_presentation_versions_owner_id"), "presentation_versions", ["owner_id"]
    )
    op.create_index(
        op.f("ix_presentation_versions_presentation_id"),
        "presentation_versions",
        ["presentation_id"],
    )
    op.create_foreign_key(
        CURRENT_VERSION_FK,
        "presentations",
        "presentation_versions",
        ["current_version_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "chunks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        _jsonb_list("heading_path"),
        _jsonb_list("pages"),
        sa.Column("element_type", sa.String(length=32), server_default="text", nullable=False),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("token_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("text_hash", sa.String(length=64), nullable=False),
        _owner(),
        _created(),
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

    op.create_table(
        "slide_sources",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("slide_index", sa.Integer(), nullable=False),
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("score", sa.Float(), server_default="0", nullable=False),
        _owner(),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["chunks.id"],
            name=op.f("fk_slide_sources_chunk_id_chunks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["presentation_versions.id"],
            name=op.f("fk_slide_sources_version_id_presentation_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "version_id", "slide_index", "chunk_id", name=op.f("pk_slide_sources")
        ),
    )
    op.create_index(op.f("ix_slide_sources_owner_id"), "slide_sources", ["owner_id"])


def downgrade() -> None:
    op.drop_table("slide_sources")
    op.drop_table("chunks")
    op.drop_constraint(CURRENT_VERSION_FK, "presentations", type_="foreignkey")
    op.drop_table("presentation_versions")
    op.drop_table("documents")
    op.drop_table("jobs")
    op.drop_table("presentations")
    op.drop_table("users")
