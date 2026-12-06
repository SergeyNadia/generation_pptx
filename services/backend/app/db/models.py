"""Таблицы базы app (раздел 3.8). Во всех таблицах есть owner_id.

Статусы и сценарии хранятся строками с CHECK-ограничениями: так проще эволюционировать,
чем с enum-типами Postgres.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import OWNER_ID_LENGTH, Base, CreatedAtMixin, OwnedMixin

JOB_STATUSES = ("queued", "running", "needs_input", "succeeded", "failed", "cancelled")
JOB_SCENARIOS = ("generate", "edit", "from_docs")
JOB_ENGINES = ("graph", "agent")
DOCUMENT_STATUSES = ("uploaded", "clean", "infected", "parsed", "rejected", "indexed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class User(CreatedAtMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # owner_id пользователя = sub в JWT; им помечены все его данные.
    owner_id: Mapped[str] = mapped_column(String(OWNER_ID_LENGTH), unique=True)
    login: Mapped[str] = mapped_column(String(128), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class Job(OwnedMixin, CreatedAtMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(_in("status", JOB_STATUSES), name="status"),
        CheckConstraint(f"scenario IS NULL OR {_in('scenario', JOB_SCENARIOS)}", name="scenario"),
        CheckConstraint(_in("engine", JOB_ENGINES), name="engine"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    scenario: Mapped[str | None] = mapped_column(String(16))
    router_outcome: Mapped[str | None] = mapped_column(String(32))
    engine: Mapped[str] = mapped_column(String(8), default="graph", server_default="graph")
    request_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    error: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, unique=True)
    presentation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("presentations.id", ondelete="SET NULL")
    )
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0, server_default="0")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Presentation(OwnedMixin, CreatedAtMixin, Base):
    __tablename__ = "presentations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Откат версии — смена этого указателя (раздел 3.8).
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "presentation_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_presentations_current_version_id_presentation_versions",
        )
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PresentationVersion(OwnedMixin, CreatedAtMixin, Base):
    __tablename__ = "presentation_versions"
    __table_args__ = (UniqueConstraint("presentation_id", "version_no"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    presentation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("presentations.id", ondelete="CASCADE"), index=True
    )
    version_no: Mapped[int] = mapped_column(Integer)
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("presentation_versions.id", ondelete="SET NULL")
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    file_key: Mapped[str] = mapped_column(Text)
    # Операции редактирования, из которых получена версия (сценарий 2).
    operations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    slide_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # SHA-256 XML каждого слайда: сверка нетронутых слайдов после правки (раздел 5.3).
    slide_hashes: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    # Этап 9: PNG-превью previews/<owner>/<version>/NNN.png и замечания проверок (не ошибки).
    preview_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    warnings: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")


class Document(OwnedMixin, CreatedAtMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(_in("status", DOCUMENT_STATUSES), name="status"),
        UniqueConstraint("owner_id", "job_id", "sha256"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    upload_key: Mapped[str] = mapped_column(Text)
    parsed_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="uploaded", server_default="uploaded")
    reject_reason: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(8))


class Chunk(OwnedMixin, CreatedAtMixin, Base):
    """Текст и метаданные чанка; векторы этого же чанка лежат в Qdrant под тем же id."""

    __tablename__ = "chunks"
    __table_args__ = (UniqueConstraint("document_id", "ordinal"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    heading_path: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    pages: Mapped[list[int]] = mapped_column(JSONB, default=list, server_default="[]")
    element_type: Mapped[str] = mapped_column(String(32), default="text", server_default="text")
    language: Mapped[str | None] = mapped_column(String(8))
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    text_hash: Mapped[str] = mapped_column(String(64), index=True)


class SlideSource(OwnedMixin, Base):
    """Связь «слайд → чанк» для проверки привязки и RAGAS (раздел 1)."""

    __tablename__ = "slide_sources"

    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("presentation_versions.id", ondelete="CASCADE"), primary_key=True
    )
    slide_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chunks.id", ondelete="CASCADE"), primary_key=True
    )
    score: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
