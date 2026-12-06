"""Этап 2: контрактные тесты портов — одни и те же тесты для фейка и настоящей реализации.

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
    NewChunk,
    NewDocument,
    NewVersion,
    NotFoundError,
    Repository,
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
            s3_public_endpoint=s3.public_endpoint,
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


def chunk(doc_id: uuid.UUID, ordinal: int, text: str = "") -> NewChunk:
    body = text or f"Чанк {ordinal}: выручка выросла"
    return NewChunk(
        id=uuid.uuid5(doc_id, f"{ordinal}:{body}"),
        ordinal=ordinal,
        text=body,
        heading_path=("Отчёт", "Итоги"),
        pages=(1, 2),
        element_type="text",
        language="ru",
        token_count=12,
        text_hash=f"{ordinal:064d}",
    )


def test_chunks_replace_list_get_and_isolation(repo: Repository) -> None:
    job = repo.create_job(A, "x")
    doc = repo.add_document(A, job.id, new_doc())
    other = repo.add_document(A, job.id, new_doc("c" * 64))
    first = [chunk(doc.id, n) for n in range(3)]
    stored = repo.replace_chunks(A, doc.id, first)
    assert [c.ordinal for c in stored] == [0, 1, 2]
    assert stored[0].heading_path == ["Отчёт", "Итоги"]
    assert stored[0].pages == [1, 2]
    assert (stored[0].job_id, stored[0].owner_id) == (job.id, A)
    repo.replace_chunks(A, other.id, [chunk(other.id, 0, "другой документ")])

    assert [c.document_id for c in repo.list_chunks(A, job.id)] == [doc.id] * 3 + [other.id]
    assert repo.list_chunks(B, job.id) == []
    wanted = [first[2].id, uuid.uuid4(), first[0].id]
    assert [c.id for c in repo.get_chunks(A, job.id, wanted)] == [first[2].id, first[0].id]
    assert repo.get_chunks(B, job.id, wanted) == []
    assert repo.get_chunks(A, uuid.uuid4(), wanted) == []
    with pytest.raises(NotFoundError):
        repo.replace_chunks(B, doc.id, first)


def test_chunks_replace_is_idempotent_and_drops_stale(repo: Repository) -> None:
    job = repo.create_job(A, "x")
    doc = repo.add_document(A, job.id, new_doc())
    first = [chunk(doc.id, n) for n in range(4)]
    repo.replace_chunks(A, doc.id, first)
    repo.replace_chunks(A, doc.id, first)
    assert len(repo.list_chunks(A, job.id)) == 4
    # переобработка: чанк 1 изменился, чанка 3 больше нет
    second = [first[0], chunk(doc.id, 1, "новый текст"), first[2]]
    repo.replace_chunks(A, doc.id, second)
    assert [c.id for c in repo.list_chunks(A, job.id)] == [c.id for c in second]
    repo.replace_chunks(A, doc.id, [])
    assert repo.list_chunks(A, job.id) == []


def test_chunk_text_is_data_not_sql(repo: Repository) -> None:
    job = repo.create_job(A, "x")
    doc = repo.add_document(A, job.id, new_doc())
    payload = '\'); DROP TABLE chunks; -- <chunk id="x">'
    [stored] = repo.replace_chunks(A, doc.id, [chunk(doc.id, 0, payload)])
    assert stored.text == payload
    assert repo.list_chunks(A, job.id)[0].text == payload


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
    url = files.presign_get(key, ttl_s=60, download_name="Отчёт.pdf")
    assert key in url
    files.delete(key)
    assert not files.exists(key)
    with pytest.raises(ObjectNotFoundError):
        files.get(key)
    files.delete(key)  # удаление отсутствующего объекта — не ошибка


@pytest.mark.parametrize("method", ["put", "get", "exists", "delete", "presign_get"])
def test_filestore_rejects_bad_keys(files: FileStore, method: str) -> None:
    args: dict[str, tuple[Any, ...]] = {
        "put": (b"x",),
        "get": (),
        "exists": (),
        "delete": (),
        "presign_get": (60,),
    }
    with pytest.raises(InvalidKeyError):
        getattr(files, method)("uploads/../../etc/passwd", *args[method])
