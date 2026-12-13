"""Контрактные тесты портов backend — одни и те же тесты для фейка и настоящей реализации.

Чанков в базе app нет: текст и векторы чанков живут в Qdrant (Retriever mcp), backend хранит
только связь «слайд версии → id чанка» (slide_sources) для показа источников.

Параметр `sql` и `s3` требует настоящих Postgres и SeaweedFS (метка integration).
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import MemoryFileStore, MemoryRepository
from app.adapters.s3_filestore import ObjectNotFoundError
from app.adapters.sql_repository import SqlRepository
from app.core.keys import InvalidKeyError
from app.core.ports import (
    AlreadyExistsError,
    FileStore,
    NewDocument,
    NewVersion,
    NotFoundError,
    Repository,
    SlideSourceRecord,
)
from app.db import migrate
from app.db.engine import make_engine
from app.db.models import Job, Presentation, User
from app.main import make_filestore
from app.settings import Settings
from pydantic import SecretStr
from sqlalchemy import delete

A, B = "owner_a", "owner_b"


@pytest.fixture(params=["memory", pytest.param("sql", marks=pytest.mark.integration)])
def repo(request: pytest.FixtureRequest) -> Iterator[Repository]:
    if request.param == "memory":
        yield MemoryRepository()
        return
    pg = request.getfixturevalue("pg")
    engine = make_engine(
        Settings(pg_host=pg.host, pg_port=pg.port, app_db_password=SecretStr(pg.app_password))
    )
    migrate.upgrade(engine)
    with engine.begin() as conn:
        for model in (Presentation, Job, User):
            conn.execute(delete(model))
    yield SqlRepository(engine)
    engine.dispose()


@pytest.fixture(params=["memory", pytest.param("s3", marks=pytest.mark.integration)])
def files(request: pytest.FixtureRequest) -> FileStore:
    if request.param == "memory":
        return MemoryFileStore()
    s3 = request.getfixturevalue("s3")
    store = make_filestore(
        Settings(
            s3_endpoint=s3.endpoint,
            s3_access_key=SecretStr(s3.access_key),
            s3_secret_key=SecretStr(s3.secret_key),
            s3_bucket="pptxgen-contract",
        )
    )
    store.ensure_bucket()
    return store


def new_doc(sha: str = "a" * 64, key: str = "uploads/owner_a/j/x.pdf") -> NewDocument:
    return NewDocument("Отчёт.pdf", "application/pdf", 10, sha, key)


# ---------------------------------------------------------------- Repository: пользователи


def test_users(repo: Repository) -> None:
    user = repo.create_user("alice", "hash", owner_id=A)
    assert repo.get_user_by_login("alice") == user
    assert repo.get_user_by_owner(A) == user
    assert repo.get_user_by_login("nobody") is None
    with pytest.raises(AlreadyExistsError):
        repo.create_user("alice", "hash2", owner_id="other")


# ---------------------------------------------------------------- Repository: задачи


def test_job_lifecycle_and_isolation(repo: Repository) -> None:
    job = repo.create_job(A, "презентация про рынок")
    assert job.status == "queued"
    assert job.cost_usd == Decimal(0)
    assert repo.get_job(A, job.id) == job
    assert repo.get_job(B, job.id) is None  # чужая задача не видна
    updated = repo.update_job(A, job.id, status="running", scenario="generate")
    assert (updated.status, updated.scenario) == ("running", "generate")
    assert updated.updated_at >= job.updated_at
    with pytest.raises(NotFoundError):
        repo.update_job(B, job.id, status="failed")
    with pytest.raises(ValueError, match="нельзя менять"):
        repo.update_job(A, job.id, owner_id=B)
    assert repo.get_job(A, job.id).status == "running"  # type: ignore[union-attr]


def test_list_jobs_only_own_newest_first(repo: Repository) -> None:
    first = repo.create_job(A, "1")
    second = repo.create_job(A, "2")
    repo.create_job(B, "чужая")
    listed = repo.list_jobs(A)
    assert [j.id for j in listed] == [second.id, first.id]


def test_create_job_with_given_id(repo: Repository) -> None:
    job_id = uuid.uuid4()
    assert repo.create_job(A, "x", job_id=job_id).id == job_id
    with pytest.raises(AlreadyExistsError):
        repo.create_job(A, "y", job_id=job_id)


@pytest.mark.parametrize(
    "payload",
    ["'; DROP TABLE jobs; --", "Robert'); DELETE FROM users;--", "\\x00\\' OR 1=1 --", "%_%"],
)
def test_text_fields_are_data_not_sql(repo: Repository, payload: str) -> None:
    job = repo.create_job(A, payload)
    assert repo.get_job(A, job.id).request_text == payload  # type: ignore[union-attr]
    assert len(repo.list_jobs(A)) == 1  # таблица цела


# ---------------------------------------------------------------- Repository: документы


def test_documents(repo: Repository) -> None:
    job = repo.create_job(A, "x")
    doc = repo.add_document(A, job.id, new_doc())
    assert doc.status == "uploaded"
    assert repo.list_documents(A, job.id) == [doc]
    assert repo.list_documents(B, job.id) == []
    with pytest.raises(AlreadyExistsError):
        repo.add_document(A, job.id, new_doc())  # тот же sha256 в той же задаче
    with pytest.raises(NotFoundError):
        repo.add_document(B, job.id, new_doc("b" * 64))  # чужая задача
    updated = repo.update_document(A, doc.id, status="clean")
    assert updated.status == "clean"
    with pytest.raises(NotFoundError):
        repo.update_document(B, doc.id, status="rejected")


# ---------------------------------------------------------------- Repository: чанки


def test_slide_sources_replace_dedupe_and_isolation(repo: Repository) -> None:
    pres = repo.create_presentation(A, "Доклад")
    version = repo.add_version(A, pres.id, NewVersion(file_key="versions/owner_a/p/1.pptx"))
    chunk_a, chunk_b = uuid.uuid4(), uuid.uuid4()
    sources = [
        SlideSourceRecord(2, chunk_b, 0.5),
        SlideSourceRecord(1, chunk_a, 0.9),
        SlideSourceRecord(1, chunk_a, 0.8),  # повтор пары (слайд, чанк)
    ]
    repo.add_slide_sources(A, version.id, sources)
    stored = repo.list_slide_sources(A, version.id)
    assert [(s.slide_index, s.chunk_id) for s in stored] == [(1, chunk_a), (2, chunk_b)]
    repo.add_slide_sources(A, version.id, [SlideSourceRecord(3, chunk_a, 0.1)])  # замена
    assert [s.slide_index for s in repo.list_slide_sources(A, version.id)] == [3]
    assert repo.list_slide_sources(B, version.id) == []
    with pytest.raises(NotFoundError):
        repo.add_slide_sources(B, version.id, sources)


# ---------------------------------------------------------------- Repository: версии


def test_versions_numbering_current_and_rollback(repo: Repository) -> None:
    pres = repo.create_presentation(A, "Доклад")
    v1 = repo.add_version(
        A, pres.id, NewVersion(file_key="versions/owner_a/p/1.pptx", slide_count=5)
    )
    v2 = repo.add_version(
        A,
        pres.id,
        NewVersion(
            file_key="versions/owner_a/p/2.pptx",
            parent_version_id=v1.id,
            operations=({"op": "delete_slide", "slide": 2},),
            slide_count=4,
            slide_hashes=("h1", "h2"),
        ),
    )
    assert (v1.version_no, v2.version_no) == (1, 2)
    assert v2.operations == [{"op": "delete_slide", "slide": 2}]
    assert v2.slide_hashes == ["h1", "h2"]
    assert repo.get_presentation(A, pres.id).current_version_id == v2.id  # type: ignore[union-attr]
    assert [v.id for v in repo.list_versions(A, pres.id)] == [v1.id, v2.id]
    rolled = repo.set_current_version(A, pres.id, v1.id)
    assert rolled.current_version_id == v1.id


def test_presentation_with_given_id_is_idempotent(repo: Repository) -> None:
    """id презентации выдаёт backend от id задачи: повторная запись итога — та же строка."""
    wanted = uuid.uuid4()
    first = repo.create_presentation(A, "Доклад", presentation_id=wanted)
    assert first.id == wanted
    with pytest.raises(AlreadyExistsError):
        repo.create_presentation(A, "Доклад", presentation_id=wanted)
    with pytest.raises(AlreadyExistsError):  # чужой владелец не займёт тот же id
        repo.create_presentation(B, "Чужой", presentation_id=wanted)
    version_id = uuid.uuid4()
    version = repo.add_version(
        A,
        wanted,
        NewVersion(file_key=f"versions/owner_a/{wanted}/{version_id}.pptx", id=version_id),
    )
    assert version.id == version_id


def test_versions_isolation(repo: Repository) -> None:
    pres = repo.create_presentation(A, "Доклад")
    other = repo.create_presentation(A, "Другой")
    v1 = repo.add_version(A, pres.id, NewVersion(file_key="versions/owner_a/p/1.pptx"))
    assert repo.get_presentation(B, pres.id) is None
    assert repo.get_version(B, v1.id) is None
    assert repo.list_versions(B, pres.id) == []
    assert repo.list_presentations(B) == []
    with pytest.raises(NotFoundError):
        repo.add_version(B, pres.id, NewVersion(file_key="versions/owner_b/p/x.pptx"))
    with pytest.raises(NotFoundError):
        repo.set_current_version(B, pres.id, v1.id)
    with pytest.raises(NotFoundError):  # версия другой презентации
        repo.set_current_version(A, other.id, v1.id)
    with pytest.raises(NotFoundError):  # родитель из другой презентации
        repo.add_version(
            A, other.id, NewVersion(file_key="versions/owner_a/o/1.pptx", parent_version_id=v1.id)
        )


# ---------------------------------------------------------------- FileStore


def test_filestore_roundtrip(files: FileStore) -> None:
    key = f"uploads/owner_a/{uuid.uuid4()}/doc.pdf"
    assert not files.exists(key)
    files.put(key, b"%PDF-1.7", "application/pdf")
    assert files.exists(key)
    assert files.get(key) == b"%PDF-1.7"
    files.delete(key)
    assert not files.exists(key)
    with pytest.raises(ObjectNotFoundError):
        files.get(key)
    files.delete(key)  # удаление отсутствующего объекта — не ошибка


@pytest.mark.parametrize("method", ["put", "get", "exists", "delete"])
def test_filestore_rejects_bad_keys(files: FileStore, method: str) -> None:
    args: dict[str, tuple[Any, ...]] = {
        "put": (b"x",),
        "get": (),
        "exists": (),
        "delete": (),
    }
    with pytest.raises(InvalidKeyError):
        getattr(files, method)("uploads/../../etc/passwd", *args[method])
