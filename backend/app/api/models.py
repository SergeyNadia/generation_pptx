"""Схемы запросов и ответов REST API backend."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pptxgen_contracts.engine_api import REJECT_REASONS
from pydantic import BaseModel, ConfigDict, Field

from app.core.jobs import question_for
from app.core.ports import DocumentRecord, JobRecord, PresentationRecord, VersionRecord

Login = Field(pattern=r"^[A-Za-z0-9_.@-]{3,64}$")
Password = Field(min_length=8, max_length=128)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: str = Login
    password: str = Password


class UserOut(BaseModel):
    owner_id: str
    login: str


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 — тип токена, не секрет
    expires_in: int


class ErrorDetail(BaseModel):
    filename: str | None
    code: str
    message: str


class ErrorOut(BaseModel):
    code: str
    message: str
    details: list[ErrorDetail] = Field(default_factory=list)


class DocumentOut(BaseModel):
    id: uuid.UUID
    filename: str
    media_type: str
    size_bytes: int
    status: str
    reject_reason: str | None
    reject_message: str | None = None  # причина Quality Gate по-русски, для интерфейса
    language: str | None = None

    @classmethod
    def of(cls, doc: DocumentRecord) -> "DocumentOut":
        return cls(
            id=doc.id,
            filename=doc.filename,
            media_type=doc.media_type,
            size_bytes=doc.size_bytes,
            status=doc.status,
            reject_reason=doc.reject_reason,
            reject_message=REJECT_REASONS.get(doc.reject_reason) if doc.reject_reason else None,
            language=doc.language,
        )


class JobOut(BaseModel):
    id: uuid.UUID
    status: str
    scenario: str | None
    outcome: str | None
    question: str | None
    error: str | None
    request_text: str
    presentation_id: uuid.UUID | None
    engine: str = "graph"
    cost_usd: Decimal
    tokens_in: int
    tokens_out: int
    created_at: datetime
    updated_at: datetime
    documents: list[DocumentOut] | None = None

    @classmethod
    def of(cls, job: JobRecord, documents: list[DocumentRecord] | None = None) -> "JobOut":
        return cls(
            id=job.id,
            status=job.status,
            scenario=job.scenario,
            outcome=job.router_outcome,
            question=question_for(job),
            error=job.error,
            request_text=job.request_text,
            presentation_id=job.presentation_id,
            engine=job.engine,
            cost_usd=job.cost_usd,
            tokens_in=job.tokens_in,
            tokens_out=job.tokens_out,
            created_at=job.created_at,
            updated_at=job.updated_at,
            documents=[DocumentOut.of(d) for d in documents] if documents is not None else None,
        )


class ReplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=4000)
    choice: Literal["source", "rebuild"] | None = None


class VersionOut(BaseModel):
    id: uuid.UUID
    version_no: int
    parent_version_id: uuid.UUID | None
    slide_count: int
    created_at: datetime
    is_current: bool
    preview_count: int = 0
    warnings: list[str] = Field(default_factory=list)

    @classmethod
    def of(cls, version: VersionRecord, current: uuid.UUID | None) -> "VersionOut":
        return cls(
            id=version.id,
            version_no=version.version_no,
            parent_version_id=version.parent_version_id,
            slide_count=version.slide_count,
            created_at=version.created_at,
            is_current=version.id == current,
            preview_count=version.preview_count,
            warnings=list(version.warnings),
        )


class PresentationOut(BaseModel):
    id: uuid.UUID
    title: str
    current_version_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    versions: list[VersionOut] | None = None

    @classmethod
    def of(
        cls, presentation: PresentationRecord, versions: list[VersionRecord] | None = None
    ) -> "PresentationOut":
        current = presentation.current_version_id
        return cls(
            id=presentation.id,
            title=presentation.title,
            current_version_id=current,
            created_at=presentation.created_at,
            updated_at=presentation.updated_at,
            versions=[VersionOut.of(v, current) for v in versions]
            if versions is not None
            else None,
        )


class RollbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: uuid.UUID


class LinkOut(BaseModel):
    url: str  # путь на backend (через BFF frontend: /api/backend + url)


class PreviewsOut(BaseModel):
    urls: list[str]  # пути PNG по слайдам на backend, по порядку


class EditIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
