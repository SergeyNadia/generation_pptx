"""Политика docker-compose.yml: сервисы, секреты, сети, порты, реплики и балансировщики.

Тесты читают docker-compose.yml напрямую (без Docker) и проверяют ограничения раздела 2.4
с поправками преподавателя от 07.12.2026: frontend связан только с backend (п. 1); все
операции с LLM — через mcp (п. 2), mcp спрашивает права у backend (п. 3); межсервисные JWT —
у каждого сервиса свой закрытый ключ (п. 4); очередь, балансировщики, кэш (п. 5); модели —
отдельный сервис за балансировщиком (п. 6). Отдельный тест прогоняет `docker compose config`.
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
COMPOSE: dict[str, Any] = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
NETWORKS: dict[str, dict[str, Any]] = COMPOSE["networks"]

APPLICATION = {"frontend", "backend", "worker", "mcp", "llm"}
DATA = {"postgres", "redis", "qdrant", "seaweedfs"}
BALANCERS = {"api-lb", "mcp-lb", "llm-lb"}
EXPECTED_SERVICES = APPLICATION | DATA | BALANCERS
VAR_RE = re.compile(r"\$\{([A-Z0-9_]+)(?:[:?-][^}]*)?\}")

# Кому разрешено получать каждый секрет из .env (разделы 2.4, 3.3, 6; замечание п. 4).
SECRET_ALLOWED: dict[str, set[str]] = {
    "OPENROUTER_API_KEY": {"llm"},
    "ORCHESTRATOR_API_KEY": {"llm"},
    "SLIDE_WRITER_API_KEY": {"llm"},
    "EMBEDDINGS_API_KEY": {"llm"},
    "JUDGE_API_KEY": {"llm"},
    "LANGFUSE_PUBLIC_KEY": {"llm", "mcp"},  # трейсы генераций — llm; промпты и оценки — mcp
    "LANGFUSE_SECRET_KEY": {"llm", "mcp"},
    "QDRANT_API_KEY": {"mcp", "qdrant"},
    "IMAGE_BANK_API_KEY": {"mcp"},
    # закрытый ключ сервиса — только у него самого
    "BACKEND_JWT_PRIVATE_KEY": {"backend"},
    "WORKER_JWT_PRIVATE_KEY": {"worker"},
    "MCP_JWT_PRIVATE_KEY": {"mcp"},
    "JWT_SECRET": {"backend"},
    "SERVICE_ACCESS_KEY": {"backend"},
    "S3_ACCESS_KEY": {"backend", "worker", "mcp", "seaweedfs"},
    "S3_SECRET_KEY": {"backend", "worker", "mcp", "seaweedfs"},
    "APP_DB_PASSWORD": {"backend", "worker", "postgres"},
    "LLM_DB_PASSWORD": {"llm", "postgres"},
    "POSTGRES_SUPERPASSWORD": {"postgres"},
    # у каждого сервиса свой пользователь Redis
    "REDIS_BACKEND_PASSWORD": {"backend", "redis"},
    "REDIS_WORKER_PASSWORD": {"worker", "redis"},
    "REDIS_MCP_PASSWORD": {"mcp", "redis"},
    "REDIS_LLM_PASSWORD": {"llm", "redis"},
}
# Кто чей открытый ключ знает: получатель — только ключи тех, кто к нему ходит.
PUBLIC_KEYS: dict[str, set[str]] = {
    "BACKEND_JWT_PUBLIC_KEY": {"mcp"},
    "WORKER_JWT_PUBLIC_KEY": {"mcp"},
    "MCP_JWT_PUBLIC_KEY": {"backend", "llm"},
}

# Пары сервисов, которым разрешено оказаться в общей сети.
ALLOWED_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "api-lb"),
        ("frontend", "backend"),  # сеть front: frontend и api-lb, backend — его реплики
        ("api-lb", "backend"),
        ("backend", "worker"),  # общие сети data, queue, tools, storage (друг к другу не ходят)
        ("backend", "postgres"),
        ("worker", "postgres"),
        ("backend", "redis"),
        ("worker", "redis"),
        ("backend", "mcp-lb"),
        ("worker", "mcp-lb"),
        ("backend", "mcp"),  # mcp → backend: запрос прав (замечание п. 3)
        ("worker", "mcp"),
        ("mcp-lb", "mcp"),
        ("backend", "seaweedfs"),
        ("worker", "seaweedfs"),
        ("mcp", "seaweedfs"),
        ("mcp", "llm-lb"),
        ("mcp", "llm"),  # сети models и cache
        ("llm-lb", "llm"),
        ("llm", "postgres"),
        ("mcp", "redis"),
        ("llm", "redis"),
        ("mcp", "qdrant"),
        ("llm", "mcp"),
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
        ("backend", "mcp-lb"),
        ("worker", "postgres"),
        ("worker", "seaweedfs"),
        ("worker", "redis"),
        ("worker", "mcp-lb"),
        ("mcp-lb", "mcp"),
        ("backend", "mcp"),
        ("mcp", "llm-lb"),
        ("llm-lb", "llm"),
        ("llm", "postgres"),
        ("mcp", "qdrant"),
        ("mcp", "seaweedfs"),
        ("mcp", "redis"),
        ("llm", "redis"),
    ]
}
# Связей, которых быть не должно (замечания п. 1, 2, 8).
FORBIDDEN_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "seaweedfs"),  # браузер получает файлы от backend
        ("frontend", "mcp"),
        ("frontend", "llm"),
        ("backend", "llm"),  # backend — только через mcp
        ("backend", "llm-lb"),
        ("worker", "llm"),
        ("worker", "llm-lb"),
        ("backend", "qdrant"),  # Qdrant — только ретривер mcp
        ("llm", "qdrant"),
        ("llm", "seaweedfs"),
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
        "backend": {"postgres", "seaweedfs", "redis", "mcp-lb"},
        "worker": {"postgres", "seaweedfs", "redis", "mcp-lb"},
        "mcp-lb": {"mcp"},
        "mcp": {"qdrant", "seaweedfs", "redis", "llm-lb"},
        "llm-lb": {"llm"},
        "llm": {"postgres", "redis"},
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
    forbidden = re.compile(r"OPENROUTER|LANGFUSE|QDRANT|IMAGE_BANK|_API_KEY$|LLM_URL")
    keys = set(env_mapping(SERVICES[name]))
    assert {k for k in keys if forbidden.search(k)} == set()


def test_llm_has_no_qdrant_s3_or_mcp_access() -> None:
    keys = set(env_mapping(SERVICES["llm"]))
    assert {k for k in keys if k.startswith(("QDRANT", "S3_", "MCP_", "BACKEND"))} == set()


@pytest.mark.parametrize("name", sorted(PUBLIC_KEYS))
def test_public_keys_only_where_verified(name: str) -> None:
    holders = {svc for svc, cfg in SERVICES.items() if name in env_refs(cfg)}
    assert holders == PUBLIC_KEYS[name]


def test_each_caller_signs_with_its_own_key() -> None:
    for service in ("backend", "worker", "mcp"):
        env = env_mapping(SERVICES[service])
        assert env["SERVICE_JWT_PRIVATE_KEY"] == f"${{{service.upper()}_JWT_PRIVATE_KEY}}"
    assert env_mapping(SERVICES["worker"])["SERVICE_ID"] == "worker"
    assert env_mapping(SERVICES["backend"])["SERVICE_ID"] == "backend"


def test_service_urls_go_through_balancers() -> None:
    assert env_mapping(SERVICES["frontend"])["BACKEND_INTERNAL_URL"] == "http://api-lb:8000"
    for name in ("backend", "worker"):
        assert env_mapping(SERVICES[name])["MCP_URL"] == "http://mcp-lb:8100"
    assert env_mapping(SERVICES["mcp"])["LLM_URL"] == "http://llm-lb:8200"


def test_every_secret_is_used() -> None:
    used = set().union(*(env_refs(svc) for svc in SERVICES.values()))
    assert set(SECRET_ALLOWED) <= used, sorted(set(SECRET_ALLOWED) - used)


# ---------------------------------------------------------------- сети


def test_internal_networks() -> None:
    for net in set(NETWORKS) - {"front", "egress"}:
        assert NETWORKS[net].get("internal") is True, f"{net} должна быть internal"
    assert not NETWORKS["egress"].get("internal", False)


def test_front_network_has_no_nat() -> None:
    opts = NETWORKS["front"].get("driver_opts") or {}
    assert str(opts.get("com.docker.network.bridge.enable_ip_masquerade")).lower() == "false"


def test_only_llm_and_mcp_have_egress() -> None:
    assert members("egress") == {"llm", "mcp"}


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
    """Замечание п. 1: у frontend одна сеть, и в ней только балансировщик и реплики backend."""
    assert networks_of("frontend") == {"front"}
    assert members("front") == {"frontend", "api-lb", "backend"}


def test_every_service_network_is_declared() -> None:
    for name in SERVICES:
        assert networks_of(name) <= set(NETWORKS), name


# ---------------------------------------------------------------- порты


def test_only_browser_facing_services_publish_ports() -> None:
    publishing = {name for name, svc in SERVICES.items() if svc.get("ports")}
    assert publishing == {"frontend", "api-lb"}  # S3 наружу не опубликован (замечание п. 1)


# ---------------------------------------------------------------- масштабирование (п. 5–6)


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        ("backend", "BACKEND_REPLICAS"),
        ("worker", "WORKER_REPLICAS"),
        ("mcp", "MCP_REPLICAS"),
        ("llm", "LLM_REPLICAS"),
    ],
)
def test_scaled_services_have_replicas_and_no_fixed_ports(name: str, variable: str) -> None:
    svc = SERVICES[name]
    assert variable in str((svc.get("deploy") or {}).get("replicas", ""))
    assert not svc.get("ports")  # фиксированный порт не даст запустить вторую реплику
    assert "container_name" not in svc


@pytest.mark.parametrize(
    ("balancer", "upstream"), [("api-lb", "backend"), ("mcp-lb", "mcp"), ("llm-lb", "llm")]
)
def test_balancers(balancer: str, upstream: str) -> None:
    env = env_mapping(SERVICES[balancer])
    assert env["LB_UPSTREAM_HOST"] == upstream
    assert networks_of(balancer) <= networks_of(upstream)
    assert SERVICES[balancer]["depends_on"] == {upstream: {"condition": "service_healthy"}}


def test_api_lb_hides_internal_api() -> None:
    assert env_mapping(SERVICES["api-lb"])["LB_DENY_PREFIX"] == "/internal/"
    template = (REPO / "services/lb/default.conf.template").read_text(encoding="utf-8")
    assert "resolve" in template  # реплики перечитываются из DNS Docker
    assert "least_conn" in template


def test_worker_runs_queue_consumer() -> None:
    assert SERVICES["worker"]["command"] == ["python", "-m", "app.worker"]
    assert SERVICES["worker"]["image"] == SERVICES["backend"]["image"]


def test_redis_users_per_service() -> None:
    entry = (REPO / "services/redis/entrypoint.sh").read_text(encoding="utf-8")
    assert "user default off" in entry
    for user, prefix in (
        ("backend", "~q:*"),
        ("worker", "~q:*"),
        ("mcp", "~mcp:*"),
        ("llm", "~llm:*"),
    ):
        line = next(x for x in entry.splitlines() if x.startswith(f"user {user} "))
        assert prefix in line
        assert "-@dangerous" in line
    assert "volatile-lru" in entry  # очередь без TTL не вытесняется кэшем
    for name in ("backend", "worker", "mcp", "llm"):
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
