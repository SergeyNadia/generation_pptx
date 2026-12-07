"""Этап 12: ограничение попыток входа, вход по ключу сервиса (режим B), слабый ключ."""

from typing import Any

import pytest
from app.security.ratelimit import RateLimiter
from app.settings import Settings
from pptxgen_contracts.testing import private_key
from pydantic import SecretStr
from test_api import SECRET, make_api

API_KEY = "svc-key-" + "k" * 40


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_rate_limiter_window() -> None:
    clock = Clock()
    limiter = RateLimiter(3, 60, clock)
    for _ in range(3):
        assert limiter.retry_after("a") == 0
        limiter.hit("a")
    assert limiter.retry_after("a") == 61
    assert limiter.retry_after("b") == 0  # ключи независимы
    clock.now += 30
    assert limiter.retry_after("a") == 31
    clock.now += 30
    assert limiter.retry_after("a") == 0  # самая старая попытка вышла из окна
    limiter.hit("a")
    limiter.reset("a")
    assert limiter.retry_after("a") == 0


def test_login_bruteforce_limited() -> None:
    api = make_api(login_max_attempts=3, login_window_s=300)
    api.client.post("/auth/register", json={"login": "alice", "password": "password123"})
    for _ in range(3):
        bad = api.client.post("/auth/login", json={"login": "alice", "password": "wrong-pass"})
        assert bad.status_code == 401
    blocked = api.client.post("/auth/login", json={"login": "alice", "password": "password123"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    # другой логин не задет; регистр логина не обходит лимит
    assert (
        api.client.post("/auth/login", json={"login": "ALICE", "password": "x" * 8}).status_code
        == 429
    )
    api.client.post("/auth/register", json={"login": "bob", "password": "password123"})
    ok = api.client.post("/auth/login", json={"login": "bob", "password": "password123"})
    assert ok.status_code == 200


def test_successful_login_resets_counter() -> None:
    api = make_api(login_max_attempts=3)
    api.client.post("/auth/register", json={"login": "alice", "password": "password123"})
    for _ in range(5):
        for _ in range(2):
            api.client.post("/auth/login", json={"login": "alice", "password": "wrong-pass"})
        good = api.client.post("/auth/login", json={"login": "alice", "password": "password123"})
        assert good.status_code == 200


def svc(owner: str, key: str = API_KEY) -> dict[str, str]:
    return {"X-Api-Key": key, "X-Owner-Id": owner}


def test_service_key_mode_b() -> None:
    api = make_api(service_access_key=SecretStr(API_KEY))
    me = api.client.get("/auth/me", headers=svc("user-42"))
    assert me.status_code == 200
    assert me.json()["owner_id"] == "svc-user-42"
    job = api.client.post("/jobs", data={"text": "Сделай 3 слайда про чай"}, headers=svc("user-42"))
    assert job.status_code == 201, job.text
    job_id = job.json()["id"]
    # другой владелец того же сервиса не видит задачу
    assert api.client.get(f"/jobs/{job_id}", headers=svc("user-43")).status_code == 404
    assert api.client.get(f"/jobs/{job_id}", headers=svc("user-42")).status_code == 200


def test_service_owner_cannot_collide_with_users() -> None:
    api = make_api(service_access_key=SecretStr(API_KEY))
    headers = api.headers("alice")
    owner = api.owner("alice")
    job = api.client.post("/jobs", data={"text": "Сделай 3 слайда"}, headers=headers).json()
    # ключ сервиса с owner_id пользователя получает другой owner (svc-…) и не видит его данных
    assert api.client.get(f"/jobs/{job['id']}", headers=svc(owner)).status_code == 404


@pytest.mark.parametrize("owner", ["", "a" * 57, "../x", "a b", "a/b", "a.b"])
def test_service_owner_validated(owner: str) -> None:
    api = make_api(service_access_key=SecretStr(API_KEY))
    assert api.client.get("/auth/me", headers=svc(owner)).status_code == 422


def test_service_key_wrong_or_disabled() -> None:
    disabled = make_api()
    assert disabled.client.get("/auth/me", headers=svc("u1")).status_code == 401
    api = make_api(service_access_key=SecretStr(API_KEY), login_max_attempts=3)
    for _ in range(3):
        assert api.client.get("/auth/me", headers=svc("u1", "wrong")).status_code == 401
    # перебор ключа упирается в лимит по адресу — даже с верным ключом
    assert api.client.get("/auth/me", headers=svc("u1")).status_code == 429


def test_weak_service_key_rejected_in_prod() -> None:
    base = {"jwt_secret": SecretStr(SECRET), "app_db_password": SecretStr("p" * 20)}
    strong = {"s3_access_key": SecretStr("a" * 20), "s3_secret_key": SecretStr("b" * 20)}
    settings = Settings(
        env="prod",
        service_jwt_private_key=SecretStr(private_key("backend")),
        service_access_key=SecretStr("short"),
        **base,
        **strong,
    )
    with pytest.raises(RuntimeError, match="SERVICE_ACCESS_KEY"):
        settings.check_secrets()
    ok = settings.model_copy(update={"service_access_key": SecretStr(API_KEY)})
    assert ok.check_secrets() == []
    off = settings.model_copy(update={"service_access_key": SecretStr("")})
    assert off.check_secrets() == []


def test_agent_has_no_shell_or_network_tools() -> None:
    """LLM06: у Deep Agent нет выполнения команд и сети — только наши 4 инструмента и
    виртуальная ФС deepagents в состоянии агента (StateBackend), без доступа к диску."""
    from deepagents import create_deep_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    bound: list[str] = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> "Model":
            bound.extend(getattr(t, "name", None) or t.get("name", "") for t in tools)
            return self

    agent = create_deep_agent(
        model=Model(messages=iter([AIMessage(content="ok")])), tools=[], system_prompt="x"
    )
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]})
    assert bound
    assert not {"execute", "shell", "bash", "fetch", "http_request"} & set(bound)


def test_system_prompts_hold_no_secrets() -> None:
    """LLM07: утечка системного промпта ничего не раскрывает — в нём нет ключей, адресов
    сервисов и данных других пользователей; защита держится на коде, а не на промпте."""
    import re

    from app.core import prompts
    from app.core.prompt_store import BUNDLED

    texts = [spec.text for spec in BUNDLED.values()]
    texts += [v for k, v in vars(prompts).items() if k.isupper() and isinstance(v, str)]
    assert len(texts) >= 7
    for text in texts:
        assert not re.search(r"https?://|sk-|api[_-]?key|token|password|секрет", text, re.I)
