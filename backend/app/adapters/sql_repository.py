"""Repository на SQLAlchemy → Postgres (база app).

Каждый запрос ограничен owner_id; SQL строится только выражениями SQLAlchemy с параметрами
(раздел 6), сырой текст запросов запрещён линтером.
"""

import uuid
from dataclasses import fields
from typing import Any

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.ports import (
    DOCUMENT_UPDATABLE,
    JOB_UPDATABLE,
    AlreadyExistsError,
    ChunkRecord,
    DocumentRecord,
    JobRecord,
    NewChunk,
    NewDocument,
    NewVersion,
    NotFoundError,
    PresentationRecord,
    SlideSourceRecord,
    UserRecord,
    VersionRecord,
)
from app.db.models import (
    Chunk,
    Document,
    Job,
    Presentation,
    PresentationVersion,
    SlideSource,
    User,
)


def _record[R](cls: type[R], row: Any) -> R:
    return cls(**{f.name: getattr(row, f.name) for f in fields(cls)})  # type: ignore[arg-type]


def _check_changes(changes: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = set(changes) - allowed
    if unknown:
        raise ValueError(f"нельзя менять поля: {sorted(unknown)}")


class SqlRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    def _session(self) -> Session:
        return self._sessions()

    # ── пользователи
    def create_user(self, login: str, password_hash: str, owner_id: str) -> UserRecord:
        try:
            with self._session() as s, s.begin():
                user = User(login=login, password_hash=password_hash, owner_id=owner_id)
                s.add(user)
                s.flush()
                s.refresh(user)
                return _record(UserRecord, user)
        except IntegrityError as error:
            raise AlreadyExistsError("логин занят") from error

    def get_user_by_login(self, login: str) -> UserRecord | None:
        with self._session() as s:
            user = s.scalar(select(User).where(User.login == login))
            return _record(UserRecord, user) if user else None

    def get_user_by_owner(self, owner_id: str) -> UserRecord | None:
        with self._session() as s:
            user = s.scalar(select(User).where(User.owner_id == owner_id))
            return _record(UserRecord, user) if user else None

    # ── задачи
    def create_job(
        self, owner_id: str, request_text: str, job_id: uuid.UUID | None = None
    ) -> JobRecord:
        try:
            with self._session() as s, s.begin():
                job = Job(id=job_id or uuid.uuid4(), owner_id=owner_id, request_text=request_text)
                s.add(job)
                s.flush()
                s.refresh(job)
                return _record(JobRecord, job)
        except IntegrityError as error:
            raise AlreadyExistsError("задача уже существует") from error

    def get_job(self, owner_id: str, job_id: uuid.UUID) -> JobRecord | None:
        with self._session() as s:
            job = s.scalar(select(Job).where(Job.id == job_id, Job.owner_id == owner_id))
            return _record(JobRecord, job) if job else None

    def list_jobs(self, owner_id: str, limit: int = 50) -> list[JobRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(Job)
                .where(Job.owner_id == owner_id)
                .order_by(Job.created_at.desc())
                .limit(limit)
            )
            return [_record(JobRecord, row) for row in rows]

    def update_job(self, owner_id: str, job_id: uuid.UUID, /, **changes: Any) -> JobRecord:
        _check_changes(changes, JOB_UPDATABLE)
        with self._session() as s, s.begin():
            job = s.scalar(
                select(Job).where(Job.id == job_id, Job.owner_id == owner_id).with_for_update()
            )
            if job is None:
                raise NotFoundError(job_id)
            for key, value in changes.items():
                setattr(job, key, value)
            s.flush()
            s.refresh(job)
            return _record(JobRecord, job)

    # ── документы
    def add_document(self, owner_id: str, job_id: uuid.UUID, doc: NewDocument) -> DocumentRecord:
        try:
            with self._session() as s, s.begin():
                job = s.scalar(select(Job.id).where(Job.id == job_id, Job.owner_id == owner_id))
                if job is None:
                    raise NotFoundError(job_id)
                row = Document(
                    owner_id=owner_id,
                    job_id=job_id,
                    filename=doc.filename,
                    media_type=doc.media_type,
                    size_bytes=doc.size_bytes,
                    sha256=doc.sha256,
                    upload_key=doc.upload_key,
                    status=doc.status,
                )
                s.add(row)
                s.flush()
                s.refresh(row)
                return _record(DocumentRecord, row)
        except IntegrityError as error:
            raise AlreadyExistsError("такой файл уже загружен в эту задачу") from error

    def list_documents(self, owner_id: str, job_id: uuid.UUID) -> list[DocumentRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(Document)
                .where(Document.owner_id == owner_id, Document.job_id == job_id)
                .order_by(Document.created_at, Document.id)
            )
            return [_record(DocumentRecord, row) for row in rows]

    def update_document(
        self, owner_id: str, document_id: uuid.UUID, /, **changes: Any
    ) -> DocumentRecord:
        _check_changes(changes, DOCUMENT_UPDATABLE)
        with self._session() as s, s.begin():
            row = s.scalar(
                select(Document).where(Document.id == document_id, Document.owner_id == owner_id)
            )
            if row is None:
                raise NotFoundError(document_id)
            for key, value in changes.items():
                setattr(row, key, value)
            s.flush()
            return _record(DocumentRecord, row)

    # ── связь «слайд → чанки»
    def add_slide_sources(
        self, owner_id: str, version_id: uuid.UUID, sources: list[SlideSourceRecord]
    ) -> None:
        unique = {(s.slide_index, s.chunk_id): s for s in sources}
        with self._session() as s, s.begin():
            version = s.scalar(
                select(PresentationVersion.id).where(
                    PresentationVersion.id == version_id, PresentationVersion.owner_id == owner_id
                )
            )
            if version is None:
                raise NotFoundError(version_id)
            ids = {item.chunk_id for item in unique.values()}
            own = set(
                s.scalars(select(Chunk.id).where(Chunk.owner_id == owner_id, Chunk.id.in_(ids)))
            )
            if ids - own:
                raise NotFoundError(sorted(ids - own)[0])
            s.execute(delete(SlideSource).where(SlideSource.version_id == version_id))
            for item in unique.values():
                s.add(
                    SlideSource(
                        owner_id=owner_id,
                        version_id=version_id,
                        slide_index=item.slide_index,
                        chunk_id=item.chunk_id,
                        score=item.score,
                    )
                )

    def list_slide_sources(self, owner_id: str, version_id: uuid.UUID) -> list[SlideSourceRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(SlideSource)
                .where(SlideSource.version_id == version_id, SlideSource.owner_id == owner_id)
                .order_by(SlideSource.slide_index, SlideSource.chunk_id)
            )
            return [SlideSourceRecord(r.slide_index, r.chunk_id, r.score) for r in rows]

    # ── чанки
    def replace_chunks(
        self, owner_id: str, document_id: uuid.UUID, chunks: list[NewChunk]
    ) -> list[ChunkRecord]:
        if len({c.ordinal for c in chunks}) != len(chunks):
            raise AlreadyExistsError("повтор ordinal в чанках документа")
        try:
            with self._session() as s, s.begin():
                doc = s.scalar(
                    select(Document).where(
                        Document.id == document_id, Document.owner_id == owner_id
                    )
                )
                if doc is None:
                    raise NotFoundError(document_id)
                wanted = {c.id for c in chunks}
                existing = {
                    row.id: row
                    for row in s.scalars(select(Chunk).where(Chunk.document_id == document_id))
                }
                stale = [chunk_id for chunk_id in existing if chunk_id not in wanted]
                if stale:
                    s.execute(delete(Chunk).where(Chunk.id.in_(stale)))
                    s.flush()
                rows = []
                for chunk in chunks:
                    row = existing.get(chunk.id)
                    if row is None:
                        row = Chunk(id=chunk.id, owner_id=owner_id, document_id=document_id)
                        s.add(row)
                    row.job_id = doc.job_id
                    row.ordinal = chunk.ordinal
                    row.text = chunk.text
                    row.heading_path = list(chunk.heading_path)
                    row.pages = list(chunk.pages)
                    row.element_type = chunk.element_type
                    row.language = chunk.language
                    row.token_count = chunk.token_count
                    row.text_hash = chunk.text_hash
                    rows.append(row)
                s.flush()
                for row in rows:
                    s.refresh(row)
                return sorted((_record(ChunkRecord, r) for r in rows), key=lambda r: r.ordinal)
        except IntegrityError as error:
            raise AlreadyExistsError("конфликт чанков документа") from error

    def list_chunks(self, owner_id: str, job_id: uuid.UUID) -> list[ChunkRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(Chunk)
                .join(Document, Document.id == Chunk.document_id)
                .where(Chunk.owner_id == owner_id, Chunk.job_id == job_id)
                .order_by(Document.created_at, Document.id, Chunk.ordinal)
            )
            return [_record(ChunkRecord, row) for row in rows]

    def get_chunks(
        self, owner_id: str, job_id: uuid.UUID, chunk_ids: list[uuid.UUID]
    ) -> list[ChunkRecord]:
        if not chunk_ids:
            return []
        with self._session() as s:
            rows = s.scalars(
                select(Chunk).where(
                    Chunk.owner_id == owner_id,
                    Chunk.job_id == job_id,
                    Chunk.id.in_(chunk_ids),
                )
            )
            by_id = {row.id: _record(ChunkRecord, row) for row in rows}
        return [by_id[c] for c in chunk_ids if c in by_id]

    # ── презентации и версии
    def create_presentation(self, owner_id: str, title: str) -> PresentationRecord:
        with self._session() as s, s.begin():
            row = Presentation(owner_id=owner_id, title=title)
            s.add(row)
            s.flush()
            s.refresh(row)
            return _record(PresentationRecord, row)

    def get_presentation(
        self, owner_id: str, presentation_id: uuid.UUID
    ) -> PresentationRecord | None:
        with self._session() as s:
            row = s.scalar(
                select(Presentation).where(
                    Presentation.id == presentation_id, Presentation.owner_id == owner_id
                )
            )
            return _record(PresentationRecord, row) if row else None

    def list_presentations(self, owner_id: str, limit: int = 50) -> list[PresentationRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(Presentation)
                .where(Presentation.owner_id == owner_id)
                .order_by(Presentation.created_at.desc())
                .limit(limit)
            )
            return [_record(PresentationRecord, row) for row in rows]

    def add_version(
        self, owner_id: str, presentation_id: uuid.UUID, version: NewVersion
    ) -> VersionRecord:
        with self._session() as s, s.begin():
            presentation = s.scalar(
                select(Presentation)
                .where(Presentation.id == presentation_id, Presentation.owner_id == owner_id)
                .with_for_update()
            )
            if presentation is None:
                raise NotFoundError(presentation_id)
            if version.parent_version_id is not None:
                parent = s.scalar(
                    select(PresentationVersion.id).where(
                        PresentationVersion.id == version.parent_version_id,
                        PresentationVersion.presentation_id == presentation_id,
                        PresentationVersion.owner_id == owner_id,
                    )
                )
                if parent is None:
                    raise NotFoundError(version.parent_version_id)
            last = s.scalar(
                select(func.max(PresentationVersion.version_no)).where(
                    PresentationVersion.presentation_id == presentation_id
                )
            )
            row = PresentationVersion(
                **({"id": version.id} if version.id is not None else {}),
                owner_id=owner_id,
                presentation_id=presentation_id,
                version_no=(last or 0) + 1,
                parent_version_id=version.parent_version_id,
                job_id=version.job_id,
                file_key=version.file_key,
                operations=list(version.operations),
                slide_count=version.slide_count,
                slide_hashes=list(version.slide_hashes),
            )
            s.add(row)
            s.flush()
            presentation.current_version_id = row.id
            s.flush()
            s.refresh(row)
            return _record(VersionRecord, row)

    def get_version(self, owner_id: str, version_id: uuid.UUID) -> VersionRecord | None:
        with self._session() as s:
            row = s.scalar(
                select(PresentationVersion).where(
                    PresentationVersion.id == version_id, PresentationVersion.owner_id == owner_id
                )
            )
            return _record(VersionRecord, row) if row else None

    def set_version_report(
        self, owner_id: str, version_id: uuid.UUID, preview_count: int, warnings: list[str]
    ) -> VersionRecord:
        with self._session() as s, s.begin():
            row = s.scalar(
                select(PresentationVersion).where(
                    PresentationVersion.id == version_id, PresentationVersion.owner_id == owner_id
                )
            )
            if row is None:
                raise NotFoundError(version_id)
            row.preview_count = preview_count
            row.warnings = list(warnings)
            s.flush()
            return _record(VersionRecord, row)

    def list_versions(self, owner_id: str, presentation_id: uuid.UUID) -> list[VersionRecord]:
        with self._session() as s:
            rows = s.scalars(
                select(PresentationVersion)
                .where(
                    PresentationVersion.presentation_id == presentation_id,
                    PresentationVersion.owner_id == owner_id,
                )
                .order_by(PresentationVersion.version_no)
            )
            return [_record(VersionRecord, row) for row in rows]

    def set_current_version(
        self, owner_id: str, presentation_id: uuid.UUID, version_id: uuid.UUID
    ) -> PresentationRecord:
        with self._session() as s, s.begin():
            presentation = s.scalar(
                select(Presentation)
                .where(Presentation.id == presentation_id, Presentation.owner_id == owner_id)
                .with_for_update()
            )
            version = s.scalar(
                select(PresentationVersion.id).where(
                    PresentationVersion.id == version_id,
                    PresentationVersion.presentation_id == presentation_id,
                    PresentationVersion.owner_id == owner_id,
                )
            )
            if presentation is None or version is None:
                raise NotFoundError(version_id)
            presentation.current_version_id = version_id
            s.flush()
            s.refresh(presentation)
            return _record(PresentationRecord, presentation)
