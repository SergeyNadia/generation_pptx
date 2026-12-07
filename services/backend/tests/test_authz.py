"""Права для mcp (замечание п. 3): AccessPolicy и POST /internal/authz/check с JWT mcp."""

import uuid
from decimal import Decimal

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.api.deps import Container
from app.core.authz import AccessPolicy
from app.main import create_app
from app.settings import Settings
from fastapi.testclient import TestClient
from pptxgen_contracts.gateway_api import AuthzRequest
from pptxgen_contracts.testing import auth, trusted
from pydantic import SecretStr

OWNER = "alice"


@pytest.fixture
def repo() -> MemoryRepository:
    repo = MemoryRepository()
    repo.create_user("alice", "hash", OWNER)
    repo.create_user("bob", "hash", "bob")
    return repo


def policy(repo: MemoryRepository, service_owners: bool = False) -> AccessPolicy:
    return AccessPolicy(repo, Decimal("0.20"), ttl_s=30, service_owners=service_owners)


def running_job(repo: MemoryRepository, scenario: str = "generate") -> tuple[str, str]:
    job = repo.create_job(OWNER, "запрос")
    run_id = uuid.uuid4()
    repo.update_job(OWNER, job.id, status="running", scenario=scenario, run_id=run_id)
    return str(job.id), str(run_id)


def ask(repo: MemoryRepository, action: str, **fields: object) -> tuple[bool, str]:
    request = AuthzRequest.model_validate({"owner_id": OWNER, "action": action, **fields})
    decision = policy(repo).decide(request)
    return decision.allow, decision.reason


def test_chat_allowed_for_running_job_with_budget(repo: MemoryRepository) -> None:
    job, run = running_job(repo)
    request = AuthzRequest(owner_id=OWNER, action="llm.chat:slide-writer", job_id=job, run_id=run)
    decision = policy(repo).decide(request)
    assert decision.allow
    assert decision.budget_usd == Decimal("0.20")
    assert decision.ttl_s == 30


@pytest.mark.parametrize(
    ("scenario", "action", "allowed"),
    [
        ("generate", "rag.retrieve", False),  # генерации с нуля поиск по документам не нужен
        ("generate", "tool.parse_document", False),
        ("from_docs", "rag.retrieve", True),
        ("from_docs", "tool.parse_document", True),
        ("edit", "llm.chat:slide-writer", False),
        ("edit", "llm.chat:orchestrator", True),
        ("generate", "llm.chat:judge", False),  # судья — только для оценки
    ],
)
def test_actions_follow_scenario(
    repo: MemoryRepository, scenario: str, action: str, allowed: bool
) -> None:
    job, run = running_job(repo, scenario)
    assert ask(repo, action, job_id=job, run_id=run)[0] is allowed


def test_finished_job_and_foreign_run_are_denied(repo: MemoryRepository) -> None:
    job, run = running_job(repo)
    assert not ask(repo, "llm.chat:orchestrator", job_id=job, run_id=str(uuid.uuid4()))[0]
    repo.update_job(OWNER, uuid.UUID(job), status="succeeded")
    allowed, reason = ask(repo, "llm.chat:orchestrator", job_id=job, run_id=run)
    assert not allowed
    assert "succeeded" in reason


def test_other_owner_job_and_keys(repo: MemoryRepository) -> None:
    job, run = running_job(repo, "from_docs")
    other = AuthzRequest(owner_id="bob", action="rag.retrieve", job_id=job, run_id=run)
    assert not policy(repo).decide(other).allow  # чужая задача не находится
    key = f"uploads/bob/{job}/a.pdf"
    allowed, reason = ask(repo, "tool.parse_document", job_id=job, run_id=run, keys=[key])
    assert not allowed
    assert "другого владельца" in reason


def test_upload_scan_before_job_exists(repo: MemoryRepository) -> None:
    job = str(uuid.uuid4())  # задача ещё не записана: идёт проверка загрузки
    own = [f"uploads/{OWNER}/{job}/a.pdf"]
    assert ask(repo, "tool.scan_file", job_id=job, keys=own)[0]
    assert not ask(repo, "tool.scan_file", job_id=job)[0]  # без ключей нечего проверять
    other_job = [f"uploads/{OWNER}/{uuid.uuid4()}/a.pdf"]
    assert not ask(repo, "tool.scan_file", job_id=job, keys=other_job)[0]
    assert not ask(repo, "llm.chat:orchestrator", job_id=job)[0]  # модели — только в задаче


def test_unknown_or_blocked_owner(repo: MemoryRepository) -> None:
    request = AuthzRequest(owner_id="mallory", action="prompt.read")
    assert not policy(repo).decide(request).allow
    svc = AuthzRequest(owner_id="svc-acme", action="prompt.read")
    assert not policy(repo).decide(svc).allow  # режим B выключен
    assert policy(repo, service_owners=True).decide(svc).allow


def test_eval_scope(repo: MemoryRepository) -> None:
    judge = AuthzRequest(owner_id="eval", action="llm.chat:judge", eval=True)
    assert policy(repo).decide(judge).allow
    assert not policy(repo).decide(judge.model_copy(update={"eval": False})).allow
    scores = AuthzRequest(owner_id=OWNER, action="eval.write")
    assert not policy(repo).decide(scores).allow


# ---------------------------------------------------------------- HTTP: /internal/authz/check


@pytest.fixture
def client(repo: MemoryRepository) -> TestClient:
    settings = Settings(
        env="test",
        jwt_secret=SecretStr("x" * 40),
        trusted_service_keys=trusted("mcp"),
    )
    files = MemoryFileStore()
    container = Container(settings, repo, files, FakeModelClient(files), autostart=False)
    return TestClient(create_app(settings, run_startup=False, container=container))


def test_internal_authz_requires_mcp_token(client: TestClient, repo: MemoryRepository) -> None:
    job, run = running_job(repo)
    body = {"owner_id": OWNER, "action": "llm.chat:orchestrator", "job_id": job, "run_id": run}
    assert client.post("/internal/authz/check", json=body).status_code == 401
    for headers in (
        auth("backend", "backend", "mcp", ("authz",)),  # backend сам себя не спрашивает
        auth("mcp", "backend", "mcp", ("tools",)),  # нет права authz
        auth("mcp", "mcp", "mcp", ("authz",)),  # токен для другого получателя
    ):
        response = client.post("/internal/authz/check", json=body, headers=headers)
        assert response.status_code == 401
    ok = client.post(
        "/internal/authz/check", json=body, headers=auth("mcp", "backend", "mcp", ("authz",))
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["allow"] is True
    assert ok.json()["budget_usd"] == "0.20"


def test_internal_authz_validates_body(client: TestClient) -> None:
    headers = auth("mcp", "backend", "mcp", ("authz",))
    bad = {"owner_id": "../../x", "action": "llm.chat:orchestrator"}
    assert client.post("/internal/authz/check", json=bad, headers=headers).status_code == 422
