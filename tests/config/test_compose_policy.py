"""Политика compose.yaml: сервисы, секреты, сети, порты, реплики и балансировщики.

Тесты читают compose.yaml напрямую (без Docker) и проверяют матрицу доступа карты системы
(уровень 1): frontend связан только с backend; backend передаёт задачи в llm; llm вызывает
модели через models и инструменты через mcp; mcp на каждую операцию спрашивает доступ у
backend; Qdrant — только у mcp; ключи провайдеров — только у models; Langfuse — у llm.
Межсервисные JWT — у каждого сервиса свой закрытый ключ. Отдельный тест прогоняет
`docker compose config`.
"""

import itertools
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE: dict[str, Any] = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
NETWORKS: dict[str, dict[str, Any]] = COMPOSE["networks"]

APPLICATION = {"frontend", "backend", "worker", "llm", "mcp", "models"}
DATA = {"postgres", "redis", "qdrant", "seaweedfs"}
BALANCERS = {"api-lb", "llm-lb", "mcp-lb", "models-lb"}
EXPECTED_SERVICES = APPLICATION | DATA | BALANCERS
VAR_RE = re.compile(r"\$\{([A-Z0-9_]+)(?:[:?-][^}]*)?\}")

# Кому разрешено получать каждый секрет из .env (разделы 2.4, 3.3, 6).
SECRET_ALLOWED: dict[str, set[str]] = {
    "OPENROUTER_API_KEY": {"models"},
    "ORCHESTRATOR_API_KEY": {"models"},
    "SLIDE_WRITER_API_KEY": {"models"},
    "EMBEDDINGS_API_KEY": {"models"},
    "JUDGE_API_KEY": {"models"},
    "LANGFUSE_PUBLIC_KEY": {"llm"},  # Langfuse подключён к llm: трейсы, промпты, датасеты
    "LANGFUSE_SECRET_KEY": {"llm"},
    "QDRANT_API_KEY": {"mcp", "qdrant"},
    "IMAGE_BANK_API_KEY": {"mcp"},
    # закрытый ключ сервиса — только у него самого
    "BACKEND_JWT_PRIVATE_KEY": {"backend"},
    "WORKER_JWT_PRIVATE_KEY": {"worker"},
    "LLM_JWT_PRIVATE_KEY": {"llm"},
    "MCP_JWT_PRIVATE_KEY": {"mcp"},
    "JWT_SECRET": {"backend"},
    "SERVICE_ACCESS_KEY": {"backend"},
    "S3_ACCESS_KEY": {"backend", "mcp", "seaweedfs"},
    "S3_SECRET_KEY": {"backend", "mcp", "seaweedfs"},
    "APP_DB_PASSWORD": {"backend", "worker", "postgres"},
    "LLM_DB_PASSWORD": {"llm", "postgres"},
    "POSTGRES_SUPERPASSWORD": {"postgres"},
    # у каждого сервиса свой пользователь Redis
    "REDIS_BACKEND_PASSWORD": {"backend", "redis"},
    "REDIS_WORKER_PASSWORD": {"worker", "redis"},
    "REDIS_MCP_PASSWORD": {"mcp", "redis"},
    "REDIS_MODELS_PASSWORD": {"models", "redis"},
}
# Кто чей открытый ключ знает: получатель — только ключи тех, кто к нему ходит.
PUBLIC_KEYS: dict[str, set[str]] = {
    "BACKEND_JWT_PUBLIC_KEY": {"llm"},
    "WORKER_JWT_PUBLIC_KEY": {"llm"},
    "LLM_JWT_PUBLIC_KEY": {"mcp", "models"},
    "MCP_JWT_PUBLIC_KEY": {"backend"},
}

# Пары сервисов, которым разрешено оказаться в общей сети.
ALLOWED_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "api-lb"),
        ("frontend", "backend"),  # сеть front: frontend и api-lb, backend — его реплики
        ("api-lb", "backend"),
        ("backend", "worker"),  # общие сети data, queue, jobs (друг к другу не ходят)
        ("backend", "postgres"),
        ("worker", "postgres"),
        ("backend", "redis"),
        ("worker", "redis"),
        ("backend", "llm-lb"),
        ("worker", "llm-lb"),
        ("backend", "llm"),  # сеть jobs: llm-lb и реплики llm
        ("worker", "llm"),
        ("llm-lb", "llm"),
        ("backend", "mcp"),  # mcp → backend: запрос доступа (сеть authz)
        ("backend", "seaweedfs"),
        ("llm", "postgres"),
        ("llm", "mcp-lb"),
        ("llm", "mcp"),  # сети tools и egress
        ("mcp-lb", "mcp"),
        ("llm", "models-lb"),
        ("llm", "models"),  # сеть models
        ("models-lb", "models"),
        ("mcp", "seaweedfs"),
        ("mcp", "qdrant"),
        ("mcp", "redis"),
        ("models", "redis"),
    ]
}
# Пары, без которых система не работает: связь обязана быть.
REQUIRED_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "api-lb"),
        ("api-lb", "backend"),
        ("backend", "postgres"),
        ("backend", "seaweedfs"),
        ("backend", "redis"),
        ("backend", "llm-lb"),
        ("worker", "postgres"),
        ("worker", "redis"),
        ("worker", "llm-lb"),
        ("llm-lb", "llm"),
        ("llm", "postgres"),
        ("llm", "mcp-lb"),
        ("llm", "models-lb"),
        ("mcp-lb", "mcp"),
        ("models-lb", "models"),
        ("backend", "mcp"),
        ("mcp", "qdrant"),
        ("mcp", "seaweedfs"),
        ("mcp", "redis"),
        ("models", "redis"),
    ]
}
# Связей, которых быть не должно.
FORBIDDEN_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "seaweedfs"),  # браузер получает файлы от backend
        ("frontend", "llm"),
        ("frontend", "mcp"),
        ("frontend", "models"),
        ("backend", "mcp-lb"),  # backend и worker — только через llm
        ("backend", "models"),
        ("worker", "mcp"),
        ("worker", "models"),
        ("worker", "seaweedfs"),
        ("mcp", "models"),  # mcp модели не вызывает
        ("mcp", "models-lb"),
        ("backend", "qdrant"),  # Qdrant — только Retriever в mcp
        ("llm", "qdrant"),
        ("llm", "seaweedfs"),  # файлы — только через mcp
        ("models", "postgres"),  # models без состояния
        ("models", "qdrant"),
    ]
}


def env_mapping(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return {str(k): "" if v is None else str(v) for k, v in env.items()}


def env_refs(service: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    for value in env_mapping(service).values():
        refs.update(VAR_RE.findall(value))
    return refs


def networks_of(name: str) -> set[str]:
    nets = SERVICES[name].get("networks") or []
    return set(nets if isinstance(nets, list) else nets.keys())


def members(network: str) -> set[str]:
    return {name for name in SERVICES if network in networks_of(name)}


# ---------------------------------------------------------------- сервисы


def test_services() -> None:
    assert set(SERVICES) == EXPECTED_SERVICES


def test_no_env_file_anywhere() -> None:
    offenders = [name for name, svc in SERVICES.items() if "env_file" in svc]
    assert offenders == [], "env_file раздаёт все секреты всем сервисам (раздел 7.2)"


@pytest.mark.parametrize("name", sorted(EXPECTED_SERVICES))
def test_every_service_has_healthcheck(name: str) -> None:
    healthcheck = SERVICES[name].get("healthcheck") or {}
    assert healthcheck.get("test"), f"{name}: нет healthcheck"
    assert not healthcheck.get("disable", False)


@pytest.mark.parametrize("name", sorted(EXPECTED_SERVICES))
def test_no_privileged_or_host_network(name: str) -> None:
    svc = SERVICES[name]
    assert not svc.get("privileged", False)
    assert svc.get("network_mode") is None


def test_depends_on_waits_for_healthy() -> None:
    expected = {
        "frontend": {"api-lb"},
        "api-lb": {"backend"},
        "backend": {"postgres", "seaweedfs", "redis"},
        "worker": {"postgres", "redis", "llm-lb"},
        "llm-lb": {"llm"},
        "llm": {"postgres", "models-lb", "mcp-lb"},
        "mcp-lb": {"mcp"},
        "mcp": {"qdrant", "seaweedfs", "redis", "backend"},
        "models-lb": {"models"},
        "models": {"redis"},
    }
    for name, deps in expected.items():
        depends_on = SERVICES[name].get("depends_on") or {}
        assert set(depends_on) == deps, name
        for dep, cfg in depends_on.items():
            assert cfg.get("condition") == "service_healthy", f"{name} → {dep}"


# ---------------------------------------------------------------- секреты


@pytest.mark.parametrize("name", sorted(EXPECTED_SERVICES))
def test_service_gets_only_allowed_secrets(name: str) -> None:
    leaked = {
        var
        for var in env_refs(SERVICES[name])
        if var in SECRET_ALLOWED and name not in SECRET_ALLOWED[var]
    }
    assert leaked == set(), f"{name} получает чужие секреты: {sorted(leaked)}"


@pytest.mark.parametrize("name", ["backend", "worker"])
def test_backend_and_worker_have_no_provider_keys_by_any_name(name: str) -> None:
    forbidden = re.compile(r"OPENROUTER|LANGFUSE|QDRANT|IMAGE_BANK|_API_KEY$|MCP_URL|MODELS_URL")
    keys = set(env_mapping(SERVICES[name]))
    assert {k for k in keys if forbidden.search(k)} == set()


def test_llm_has_no_qdrant_s3_or_provider_keys() -> None:
    keys = set(env_mapping(SERVICES["llm"]))
    banned = ("QDRANT", "S3_", "OPENROUTER", "APP_DB", "BACKEND_URL", "IMAGE_BANK")
    assert {k for k in keys if k.startswith(banned) or k.endswith("_API_KEY")} == set()


def test_models_is_stateless_and_has_only_provider_keys() -> None:
    keys = set(env_mapping(SERVICES["models"]))
    assert {k for k in keys if k.startswith(("QDRANT", "S3_", "PG_", "LANGFUSE", "MCP_"))} == set()
    assert "SERVICE_JWT_PRIVATE_KEY" not in keys  # models никого не вызывает


def test_mcp_does_not_call_models() -> None:
    keys = set(env_mapping(SERVICES["mcp"]))
    assert {k for k in keys if k.startswith(("MODELS", "LLM_", "LANGFUSE", "OPENROUTER"))} == set()


@pytest.mark.parametrize("name", sorted(PUBLIC_KEYS))
def test_public_keys_only_where_verified(name: str) -> None:
    holders = {svc for svc, cfg in SERVICES.items() if name in env_refs(cfg)}
    assert holders == PUBLIC_KEYS[name]


def test_each_caller_signs_with_its_own_key() -> None:
    for service in ("backend", "worker", "llm", "mcp"):
        env = env_mapping(SERVICES[service])
        assert env["SERVICE_JWT_PRIVATE_KEY"] == f"${{{service.upper()}_JWT_PRIVATE_KEY}}"
    assert env_mapping(SERVICES["worker"])["SERVICE_ID"] == "worker"
    assert env_mapping(SERVICES["backend"])["SERVICE_ID"] == "backend"


def test_service_urls_go_through_balancers() -> None:
    assert env_mapping(SERVICES["frontend"])["BACKEND_INTERNAL_URL"] == "http://api-lb:8000"
    for name in ("backend", "worker"):
        assert env_mapping(SERVICES[name])["LLM_URL"] == "http://llm-lb:8300"
    llm = env_mapping(SERVICES["llm"])
    assert llm["MODELS_URL"] == "http://models-lb:8200"
    assert llm["MCP_URL"] == "http://mcp-lb:8100"


def test_every_secret_is_used() -> None:
    used = set().union(*(env_refs(svc) for svc in SERVICES.values()))
    assert set(SECRET_ALLOWED) <= used, sorted(set(SECRET_ALLOWED) - used)


# ---------------------------------------------------------------- сети


def test_internal_networks() -> None:
    for net in set(NETWORKS) - {"front", "egress", "models-egress"}:
        assert NETWORKS[net].get("internal") is True, f"{net} должна быть internal"
    assert not NETWORKS["egress"].get("internal", False)
    assert not NETWORKS["models-egress"].get("internal", False)


def test_front_network_has_no_nat() -> None:
    opts = NETWORKS["front"].get("driver_opts") or {}
    assert str(opts.get("com.docker.network.bridge.enable_ip_masquerade")).lower() == "false"


def test_only_llm_mcp_and_models_have_egress() -> None:
    assert members("egress") == {"llm", "mcp"}
    assert members("models-egress") == {"models"}  # OpenRouter — только у models


def test_qdrant_reachable_only_from_mcp() -> None:
    assert networks_of("qdrant") == {"vectors"}
    assert members("vectors") == {"mcp", "qdrant"}


def test_network_adjacency_matches_access_matrix() -> None:
    adjacent = {
        frozenset((a, b))
        for a, b in itertools.combinations(sorted(SERVICES), 2)
        if networks_of(a) & networks_of(b)
    }
    assert adjacent - ALLOWED_PAIRS == set(), "лишние связи между сервисами"
    assert REQUIRED_PAIRS - adjacent == set(), "не хватает обязательных связей"
    assert adjacent & FORBIDDEN_PAIRS == set(), "запрещённые связи"


def test_frontend_reaches_only_backend_side() -> None:
    """У frontend одна сеть, и в ней только балансировщик и реплики backend."""
    assert networks_of("frontend") == {"front"}
    assert members("front") == {"frontend", "api-lb", "backend"}


def test_every_service_network_is_declared() -> None:
    for name in SERVICES:
        assert networks_of(name) <= set(NETWORKS), name


# ---------------------------------------------------------------- порты


def test_only_browser_facing_services_publish_ports() -> None:
    publishing = {name for name, svc in SERVICES.items() if svc.get("ports")}
    assert publishing == {"frontend", "api-lb"}  # S3 наружу не опубликован


# ---------------------------------------------------------------- масштабирование


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        ("backend", "BACKEND_REPLICAS"),
        ("worker", "WORKER_REPLICAS"),
        ("llm", "LLM_REPLICAS"),
        ("mcp", "MCP_REPLICAS"),
        ("models", "MODELS_REPLICAS"),
    ],
)
def test_scaled_services_have_replicas_and_no_fixed_ports(name: str, variable: str) -> None:
    svc = SERVICES[name]
    assert variable in str((svc.get("deploy") or {}).get("replicas", ""))
    assert not svc.get("ports")  # фиксированный порт не даст запустить вторую реплику
    assert "container_name" not in svc


@pytest.mark.parametrize(
    ("balancer", "upstream"),
    [("api-lb", "backend"), ("llm-lb", "llm"), ("mcp-lb", "mcp"), ("models-lb", "models")],
)
def test_balancers(balancer: str, upstream: str) -> None:
    env = env_mapping(SERVICES[balancer])
    assert env["LB_UPSTREAM_HOST"] == upstream
    assert networks_of(balancer) <= networks_of(upstream)
    assert SERVICES[balancer]["depends_on"] == {upstream: {"condition": "service_healthy"}}


def test_api_lb_hides_internal_api() -> None:
    assert env_mapping(SERVICES["api-lb"])["LB_DENY_PREFIX"] == "/internal/"
    template = (REPO / "lb/docker/default.conf.template").read_text(encoding="utf-8")
    assert "resolve" in template  # реплики перечитываются из DNS Docker
    assert "least_conn" in template


def test_worker_runs_queue_consumer() -> None:
    assert SERVICES["worker"]["command"] == ["python", "-m", "app.worker"]
    assert SERVICES["worker"]["image"] == SERVICES["backend"]["image"]


def test_redis_users_per_service() -> None:
    entry = (REPO / "redis/docker/entrypoint.sh").read_text(encoding="utf-8")
    assert "user default off" in entry
    for user, prefix in (
        ("backend", "~q:*"),
        ("worker", "~q:*"),
        ("mcp", "~mcp:*"),
        ("models", "~models:*"),
    ):
        line = next(x for x in entry.splitlines() if x.startswith(f"user {user} "))
        assert prefix in line
        assert "-@dangerous" in line
    assert "volatile-lru" in entry  # очередь без TTL не вытесняется кэшем
    assert "REDIS_URL" not in env_mapping(SERVICES["llm"])  # llm Redis не нужен
    for name in ("backend", "worker", "mcp", "models"):
        url = env_mapping(SERVICES[name])["REDIS_URL"]
        assert url.startswith(f"redis://{name}:"), name


def test_published_ports_bound_to_localhost() -> None:
    for name, svc in SERVICES.items():
        for port in svc.get("ports") or []:
            assert str(port).startswith("127.0.0.1:"), f"{name}: {port} открыт на все интерфейсы"


# ---------------------------------------------------------------- mcp: изоляция


def test_mcp_hardening() -> None:
    mcp = SERVICES["mcp"]
    assert str(mcp.get("user", "")).split(":")[0] not in ("", "0", "root")
    assert mcp.get("read_only") is True
    assert "ALL" in (mcp.get("cap_drop") or [])
    assert "no-new-privileges:true" in (mcp.get("security_opt") or [])
    assert any(str(t).split(":")[0] == "/tmp" for t in mcp.get("tmpfs") or [])
    assert mcp.get("mem_limit")
    assert mcp.get("init") is True  # убитые по таймауту процессы не остаются зомби


# ---------------------------------------------------------------- docker compose config


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI не установлен")
def test_docker_compose_config_is_valid() -> None:
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env.example", "config", "-q"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
