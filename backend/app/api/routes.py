"""REST и SSE API backend: авторизация, задачи, презентации, подписанные ссылки.

Все данные запрашиваются с owner_id из JWT. Чужой объект и несуществующий неотличимы — 404.
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.api.deps import ClaimsDep, ContainerDep
from app.api.models import (
    Credentials,
    DocumentOut,
    EditIn,
    JobOut,
    LinkOut,
    PresentationOut,
    PreviewsOut,
    ReplyIn,
    RollbackIn,
    TokenOut,
    UserOut,
)
from app.core.execution import RUNNABLE_SCENARIOS
from app.core.jobs import TERMINAL_STATUSES, ConflictError
from app.core.keys import preview_key
from app.core.ports import AlreadyExistsError, NotFoundError
from app.security.auth import hash_password, issue_token, new_owner_id, verify_password
from app.security.gate import IncomingFile

router = APIRouter()
# Сравнение с фиктивным хешем, когда логина нет: время ответа не выдаёт, существует ли логин.
_DUMMY_HASH = hash_password("timing-equalizer-password")
SSE_POLL_S = 0.5
SSE_HEARTBEAT_S = 15.0


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "не найдено")


# ---------------------------------------------------------------- авторизация


@router.post("/auth/register", status_code=status.HTTP_201_CREATED, tags=["auth"])
def register(body: Credentials, container: ContainerDep) -> UserOut:
    if not container.settings.auth_registration:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "регистрация отключена")
    try:
        user = container.repo.create_user(body.login, hash_password(body.password), new_owner_id())
    except AlreadyExistsError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, "логин занят") from error
    return UserOut(owner_id=user.owner_id, login=user.login)


@router.post("/auth/login", tags=["auth"])
def login(body: Credentials, container: ContainerDep) -> TokenOut:
    limiter = container.login_limiter
    # Лимит — на логин: все запросы браузера идут через BFF frontend с одного адреса,
    # поэтому лимит по адресу заблокировал бы всех. [Допущение] перебор паролей по многим
    # логинам сразу (password spraying) этим не закрывается — нужен WAF или reverse proxy.
    keys = (f"login:{body.login.lower()}",)
    wait = limiter.retry_after(*keys)
    if wait:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "слишком много попыток входа, повторите позже",
            {"Retry-After": str(wait)},
        )
    user = container.repo.get_user_by_login(body.login)
    valid = verify_password(user.password_hash if user else _DUMMY_HASH, body.password)
    if user is None or not valid or not user.is_active:
        limiter.hit(*keys)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "неверный логин или пароль")
    limiter.reset(keys[0])
    settings = container.settings
    token = issue_token(
        user.owner_id, user.login, settings.jwt_secret.get_secret_value(), settings.jwt_ttl_min
    )
    return TokenOut(access_token=token, expires_in=settings.jwt_ttl_min * 60)


@router.get("/auth/me", tags=["auth"])
def me(claims: ClaimsDep) -> UserOut:
    return UserOut(owner_id=claims.owner_id, login=claims.login)


# ---------------------------------------------------------------- задачи


@router.post("/jobs", status_code=status.HTTP_201_CREATED, tags=["jobs"])
async def create_job(request: Request, claims: ClaimsDep, container: ContainerDep) -> JobOut:
    settings = container.settings
    form = await request.form(
        max_files=settings.max_files * 2 + 5, max_fields=10, max_part_size=64 * 1024
    )
    text = form.get("text")
    text = text if isinstance(text, str) else ""
    engine = form.get("engine") or settings.core_engine
    if engine not in ("graph", "agent"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "engine: graph или agent")
    incoming = []
    for value in form.getlist("files"):
        if isinstance(value, UploadFile):
            data = await value.read(settings.max_file_bytes + 1)  # больше лимита не читаем
            incoming.append(IncomingFile(value.filename or "", data))
    await form.close()
    result = await run_in_threadpool(container.jobs.submit, claims.owner_id, text, incoming)
    job = result.job
    if job.engine != engine:
        job = container.repo.update_job(claims.owner_id, job.id, engine=engine)
    await run_in_threadpool(container.start_job, job)
    return JobOut.of(job, result.documents)


@router.get("/jobs", tags=["jobs"])
def list_jobs(claims: ClaimsDep, container: ContainerDep) -> list[JobOut]:
    return [JobOut.of(job) for job in container.repo.list_jobs(claims.owner_id)]


@router.get("/jobs/{job_id}", tags=["jobs"])
def get_job(job_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep) -> JobOut:
    job = container.repo.get_job(claims.owner_id, job_id)
    if job is None:
        raise _not_found()
    return JobOut.of(job, container.repo.list_documents(claims.owner_id, job_id))


@router.get("/jobs/{job_id}/documents", tags=["jobs"])
def list_documents(
    job_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep
) -> list[DocumentOut]:
    if container.repo.get_job(claims.owner_id, job_id) is None:
        raise _not_found()
    return [DocumentOut.of(d) for d in container.repo.list_documents(claims.owner_id, job_id)]


@router.post("/jobs/{job_id}/reply", tags=["jobs"])
def reply(job_id: uuid.UUID, body: ReplyIn, claims: ClaimsDep, container: ContainerDep) -> JobOut:
    result = container.jobs.reply(claims.owner_id, job_id, body.text, body.choice)
    container.start_job(result.job)
    return JobOut.of(result.job, result.documents)


@router.post("/jobs/{job_id}/resume", tags=["jobs"])
def resume(job_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep) -> JobOut:
    """Продолжить прерванную или упавшую задачу генерации с последнего чекпоинта."""
    job = container.repo.get_job(claims.owner_id, job_id)
    if job is None:
        raise _not_found()
    if job.scenario not in RUNNABLE_SCENARIOS or job.status not in (
        "queued",
        "running",
        "failed",
    ):
        raise ConflictError("эту задачу нельзя продолжить")
    job = container.repo.update_job(claims.owner_id, job_id, status="queued", finished_at=None)
    container.start_job(job)
    return JobOut.of(job)


@router.get("/jobs/{job_id}/events", tags=["jobs"])
async def job_events(
    job_id: uuid.UUID, request: Request, claims: ClaimsDep, container: ContainerDep
) -> StreamingResponse:
    """SSE: событие status при каждом изменении задачи; поток закрывается в конечном статусе."""
    repo, owner = container.repo, claims.owner_id
    if await run_in_threadpool(repo.get_job, owner, job_id) is None:
        raise _not_found()
    poll_s = getattr(request.app.state, "sse_poll_s", SSE_POLL_S)
    deadline = time.monotonic() + container.settings.job_timeout_s + 60

    async def stream() -> AsyncIterator[str]:
        last: str | None = None
        last_sent = time.monotonic()
        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return
            job = await run_in_threadpool(repo.get_job, owner, job_id)
            if job is None:
                return
            payload = JobOut.of(job).model_dump_json()
            if payload != last:
                last, last_sent = payload, time.monotonic()
                yield f"event: status\ndata: {payload}\n\n"
            elif time.monotonic() - last_sent > SSE_HEARTBEAT_S:
                last_sent = time.monotonic()
                yield ": ping\n\n"
            if job.status in TERMINAL_STATUSES:
                yield f"event: end\ndata: {json.dumps({'status': job.status})}\n\n"
                return
            await asyncio.sleep(poll_s)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- презентации и версии


@router.get("/presentations", tags=["presentations"])
def list_presentations(claims: ClaimsDep, container: ContainerDep) -> list[PresentationOut]:
    return [PresentationOut.of(p) for p in container.repo.list_presentations(claims.owner_id)]


@router.get("/presentations/{presentation_id}", tags=["presentations"])
def get_presentation(
    presentation_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep
) -> PresentationOut:
    presentation = container.repo.get_presentation(claims.owner_id, presentation_id)
    if presentation is None:
        raise _not_found()
    versions = container.repo.list_versions(claims.owner_id, presentation_id)
    return PresentationOut.of(presentation, versions)


@router.post("/presentations/{presentation_id}/rollback", tags=["presentations"])
def rollback(
    presentation_id: uuid.UUID, body: RollbackIn, claims: ClaimsDep, container: ContainerDep
) -> PresentationOut:
    """Откат версии — смена указателя на текущую версию (раздел 3.8)."""
    presentation = container.repo.set_current_version(
        claims.owner_id, presentation_id, body.version_id
    )
    versions = container.repo.list_versions(claims.owner_id, presentation_id)
    return PresentationOut.of(presentation, versions)


@router.post("/presentations/{presentation_id}/edit", tags=["presentations"])
def edit_presentation(
    presentation_id: uuid.UUID, body: EditIn, claims: ClaimsDep, container: ContainerDep
) -> JobOut:
    """Сценарий 2 для уже сохранённой презентации: задача правки текущей версии."""
    presentation = container.repo.get_presentation(claims.owner_id, presentation_id)
    if presentation is None or presentation.current_version_id is None:
        raise _not_found()
    job = container.repo.create_job(claims.owner_id, body.text)
    job = container.repo.update_job(
        claims.owner_id,
        job.id,
        scenario="edit",
        router_outcome="edit",
        presentation_id=presentation_id,
        status="queued",
    )
    container.start_job(job)
    return JobOut.of(job)


PPTX_MEDIA = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
# Превью и файл версии не меняются (ключ содержит id версии): браузер может их кэшировать.
IMMUTABLE = "private, max-age=86400, immutable"


def _owned_version(container: ContainerDep, owner_id: str, version_id: uuid.UUID) -> Any:
    version = container.repo.get_version(owner_id, version_id)
    if version is None:
        raise _not_found()
    return version


@router.get("/versions/{version_id}/previews", tags=["presentations"])
def preview_links(version_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep) -> PreviewsOut:
    """Адреса PNG-превью версии. Картинки отдаёт backend (замечание п. 1: frontend ходит
    только в backend), а не хранилище по подписанной ссылке."""
    version = _owned_version(container, claims.owner_id, version_id)
    urls = [f"/versions/{version.id}/previews/{n}" for n in range(1, version.preview_count + 1)]
    return PreviewsOut(urls=urls)


@router.get("/versions/{version_id}/previews/{number}", tags=["presentations"])
def preview_image(
    version_id: uuid.UUID, number: int, request: Request, claims: ClaimsDep, container: ContainerDep
) -> Response:
    version = _owned_version(container, claims.owner_id, version_id)
    if not 1 <= number <= version.preview_count:
        raise _not_found()
    etag = f'"{version.id}-{number}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": IMMUTABLE})
    try:
        data = container.files.get(preview_key(claims.owner_id, version.id, number))
    except KeyError as error:
        raise _not_found() from error
    headers = {"ETag": etag, "Cache-Control": IMMUTABLE}
    return Response(content=data, media_type="image/png", headers=headers)


@router.get("/versions/{version_id}/download", tags=["presentations"])
def download_link(version_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep) -> LinkOut:
    """Адрес .pptx версии на backend (файл отдаёт GET /versions/{id}/file)."""
    version = _owned_version(container, claims.owner_id, version_id)
    return LinkOut(url=f"/versions/{version.id}/file")


@router.get("/versions/{version_id}/file", tags=["presentations"])
def download_file(version_id: uuid.UUID, claims: ClaimsDep, container: ContainerDep) -> Response:
    version = _owned_version(container, claims.owner_id, version_id)
    presentation = container.repo.get_presentation(claims.owner_id, version.presentation_id)
    title = (presentation.title if presentation else "") or "presentation"
    try:
        data = container.files.get(version.file_key)
    except KeyError as error:
        raise _not_found() from error
    headers = {
        "Content-Disposition": content_disposition(f"{title} v{version.version_no}.pptx"),
        "Cache-Control": IMMUTABLE,
    }
    return Response(content=data, media_type=PPTX_MEDIA, headers=headers)


_TRANSLIT = dict(
    zip(
        "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
        [
            "a",
            "b",
            "v",
            "g",
            "d",
            "e",
            "e",
            "zh",
            "z",
            "i",
            "y",
            "k",
            "l",
            "m",
            "n",
            "o",
            "p",
            "r",
            "s",
            "t",
            "u",
            "f",
            "kh",
            "ts",
            "ch",
            "sh",
            "shch",
            "",
            "y",
            "",
            "e",
            "yu",
            "ya",
        ],
        strict=True,
    )
)


def ascii_name(text: str) -> str:
    """Латиница для filename= (часть браузеров не понимает filename*): «Отчёт» → «Otchet»."""
    out = []
    for ch in text:
        low = ch.lower()
        if low in _TRANSLIT:
            latin = _TRANSLIT[low]
            out.append(latin.capitalize() if ch != low else latin)
        elif (ch.isascii() and ch.isalnum()) or ch in " .-_":
            out.append(ch)
        else:
            out.append("_")
    return "".join(out).strip() or "presentation.pptx"


def content_disposition(filename: str) -> str:
    """attachment с латинским именем и именем в UTF-8 (RFC 6266, 5987): кириллица не ломает
    заголовок, кавычки и разделители пути из названия убираются."""
    cleaned = "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\/')[:150]
    return f"attachment; filename=\"{ascii_name(cleaned)}\"; filename*=UTF-8''{quote(cleaned)}"


__all__ = ["NotFoundError", "router"]
