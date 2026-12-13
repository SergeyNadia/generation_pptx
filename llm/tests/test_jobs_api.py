"""HTTP-вход llm (уровень 2): POST /v1/jobs с потоком событий, scan_file, JWT, слоты задач.

llm принимает только backend и worker (scope jobs / scan); задача идёт в потоке, события —
NDJSON. Порты models и mcp — FakeServices.
"""

import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from llm_engine.core.prompt_store import PromptStore
from llm_engine.core.runner import JobRunner
from llm_engine.engine import build_runner
from llm_engine.fakes import FakeServices, eicar_bytes
from llm_engine.main import Engine, create_app, dump_events
from llm_engine.settings import Settings
from pptxgen_contracts.engine_api import SCOPE_JOBS, SCOPE_SCAN
from pptxgen_contracts.testing import auth, trusted

OWNER = "alice"


def make(
    workers: int = 2, runner: JobRunner | None = None
) -> tuple[TestClient, FakeServices, Engine]:
    settings = Settings(env="test", trusted_service_keys=trusted("backend", "worker"))
    services = FakeServices()
    engine = Engine(
        runner=runner or build_runner(settings, services, PromptStore(None)),
        gateway=services,  # type: ignore[arg-type]
        slots=threading.BoundedSemaphore(workers),
    )
    return TestClient(create_app(settings, run_startup=False, engine=engine)), services, engine


def token(
    job: uuid.UUID, issuer: str = "worker", scope: str = SCOPE_JOBS, **extra: Any
) -> dict[str, str]:
    context = {"run_id": str(uuid.uuid4()), "job_id": str(job), "budget_usd": "0.20", **extra}
    return auth(issuer, "llm", OWNER, (scope,), **context)


def body(job: uuid.UUID, text: str = "Презентация про кофе на 3 слайда") -> dict[str, Any]:
    return {
        "scenario": "generate",
        "engine": "graph",
        "request_text": text,
        "documents": [],
        "presentation_id": str(uuid.uuid5(job, "presentation")),
        "version_id": str(uuid.uuid5(job, "version")),
    }


def test_job_streams_events_and_result() -> None:
    client, services, _ = make()
    job = uuid.uuid4()
    response = client.post("/v1/jobs", json=body(job), headers=token(job))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = dump_events(response.content.splitlines())
    assert [e["type"] for e in events][-1] == "result"
    assert {e["stage"] for e in events if e["type"] == "status"} >= {"plan", "build", "render"}
    result = events[-1]["result"]
    assert result["presentation_id"] == str(uuid.uuid5(job, "presentation"))
    [version] = result["versions"]
    assert version["slide_count"] == 3
    assert version["file_key"] in services.decks
    assert "usage" in events[-1]


@pytest.mark.parametrize("issuer", ["backend", "worker"])
def test_backend_and_worker_may_start_jobs(issuer: str) -> None:
    client, _, _ = make()
    job = uuid.uuid4()
    response = client.post("/v1/jobs", json=body(job), headers=token(job, issuer))
    assert dump_events(response.content.splitlines())[-1]["type"] == "result"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        auth("mcp", "llm", OWNER, (SCOPE_JOBS,), run_id=str(uuid.uuid4())),  # mcp не вызывает llm
        auth("worker", "llm", OWNER, ("tools",), run_id=str(uuid.uuid4())),  # нет права jobs
        auth("worker", "models", OWNER, (SCOPE_JOBS,), run_id=str(uuid.uuid4())),  # не тот aud
    ],
)
def test_jobs_require_backend_token(headers: dict[str, str]) -> None:
    client, services, _ = make()
    response = client.post("/v1/jobs", json=body(uuid.uuid4()), headers=headers)
    assert response.status_code == 401
    assert services.calls == []


def test_token_without_run_context_is_400() -> None:
    client, _, _ = make()
    headers = auth("worker", "llm", OWNER, (SCOPE_JOBS,), budget_usd="0.2")
    assert client.post("/v1/jobs", json=body(uuid.uuid4()), headers=headers).status_code == 400


def test_body_cannot_carry_owner_or_budget() -> None:
    client, _, _ = make()
    job = uuid.uuid4()
    payload = {**body(job), "owner_id": "mallory", "budget_usd": "99"}
    assert client.post("/v1/jobs", json=payload, headers=token(job)).status_code == 422


def test_busy_when_slots_are_taken_and_conflict_for_same_job() -> None:
    client, services, engine = make(workers=1)
    assert engine.slots.acquire(blocking=False)
    job = uuid.uuid4()
    busy = client.post("/v1/jobs", json=body(job), headers=token(job))
    assert (busy.status_code, busy.json()["code"]) == (503, "busy")
    assert busy.headers["retry-after"] == "5"
    engine.slots.release()
    engine.running.add(str(job))
    conflict = client.post("/v1/jobs", json=body(job), headers=token(job))
    assert conflict.status_code == 409
    assert services.calls == []


def test_failed_job_reports_error_event() -> None:
    client, services, _ = make()
    services.max_slides = 2
    job = uuid.uuid4()
    response = client.post(
        "/v1/jobs", json=body(job, "Презентация на 3 слайда"), headers=token(job)
    )
    final = dump_events(response.content.splitlines())[-1]
    assert final["type"] == "error"
    assert final["error"]["code"] == "checks_failed"


def test_scan_file_through_mcp() -> None:
    client, services, _ = make()
    job = uuid.uuid4()
    key = f"uploads/{OWNER}/{job}/{uuid.uuid4().hex}.pdf"
    services.files[key] = b"%PDF-1.7 clean"
    headers = token(job, "backend", SCOPE_SCAN)
    clean = client.post("/v1/tools/scan_file", json={"key": key}, headers=headers)
    assert clean.json()["verdict"] == "clean"
    services.files[key] = eicar_bytes()
    infected = client.post("/v1/tools/scan_file", json={"key": key}, headers=headers).json()
    assert (infected["verdict"], infected["signature"]) == ("infected", "Eicar-Test-Signature")
    jobs_scope = client.post("/v1/tools/scan_file", json={"key": key}, headers=token(job))
    assert jobs_scope.status_code == 401  # для сканирования нужен scope scan


def test_scan_of_foreign_key_is_forbidden() -> None:
    client, services, _ = make()
    job = uuid.uuid4()
    key = f"uploads/bob/{job}/{uuid.uuid4().hex}.pdf"
    services.files[key] = b"%PDF"
    response = client.post(
        "/v1/tools/scan_file", json={"key": key}, headers=token(job, "backend", SCOPE_SCAN)
    )
    assert (response.status_code, response.json()["code"]) == (502, "forbidden")


def test_health() -> None:
    client, _, _ = make()
    body_ = client.get("/health").json()
    assert (body_["status"], body_["service"]) == ("ok", "llm")
    assert body_["checks"]["slots_free"] == "2"
    not_ready = TestClient(create_app(Settings(env="test"), run_startup=False))
    assert not_ready.get("/health").status_code == 503
