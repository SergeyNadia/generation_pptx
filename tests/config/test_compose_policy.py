"""Этап 0: политика docker-compose.yml — семь сервисов, секреты, сети, порты, healthcheck.

Тесты читают docker-compose.yml напрямую (без Docker) и проверяют неизменяемые ограничения
из раздела 2.4 и матрицу доступа 3.5. Отдельный тест прогоняет `docker compose config`,
если Docker CLI установлен.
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

EXPECTED_SERVICES = {"frontend", "backend", "postgres", "mcp", "llm", "qdrant", "seaweedfs"}
VAR_RE = re.compile(r"\$\{([A-Z0-9_]+)(?:[:?-][^}]*)?\}")

# Кому разрешено получать каждый секрет из .env (разделы 2.4, 3.3, 6).
SECRET_ALLOWED: dict[str, set[str]] = {
    "OPENROUTER_API_KEY": {"llm"},
    "ORCHESTRATOR_API_KEY": {"llm"},
    "SLIDE_WRITER_API_KEY": {"llm"},
    "EMBEDDINGS_API_KEY": {"llm"},
    "JUDGE_API_KEY": {"llm"},
    "LANGFUSE_PUBLIC_KEY": {"llm"},
    "LANGFUSE_SECRET_KEY": {"llm"},
    "QDRANT_API_KEY": {"mcp", "qdrant"},
    "IMAGE_BANK_API_KEY": {"mcp"},
    "MCP_SERVICE_TOKEN": {"llm", "mcp"},
    "LLM_SERVICE_TOKEN": {"backend", "llm"},
    "JWT_SECRET": {"backend"},
    "SERVICE_ACCESS_KEY": {"backend"},
    "S3_ACCESS_KEY": {"backend", "mcp", "seaweedfs"},
    "S3_SECRET_KEY": {"backend", "mcp", "seaweedfs"},
    "APP_DB_PASSWORD": {"backend", "postgres"},
    "LLM_DB_PASSWORD": {"llm", "postgres"},
    "POSTGRES_SUPERPASSWORD": {"postgres"},
}

# Пары сервисов, которым разрешено оказаться в общей сети (матрица 3.5).
ALLOWED_PAIRS = {
    frozenset(p)
    for p in [
        ("frontend", "backend"),
        ("frontend", "seaweedfs"),  # общая сеть front нужна для опубликованных портов
        ("backend", "seaweedfs"),
        ("backend", "postgres"),
        ("backend", "llm"),
        ("llm", "postgres"),
        ("llm", "mcp"),
        ("mcp", "seaweedfs"),
        ("mcp", "qdrant"),
    ]
}
# Пары, без которых система не работает: связь обязана быть.
REQUIRED_PAIRS = {
    frozenset(p)
    for p in [
        ("backend", "postgres"),
        ("backend", "seaweedfs"),
        ("backend", "llm"),
        ("llm", "postgres"),
        ("llm", "mcp"),
        ("mcp", "qdrant"),
        ("mcp", "seaweedfs"),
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


def test_exactly_seven_services() -> None:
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
        "frontend": {"backend"},
        "backend": {"postgres", "seaweedfs", "llm"},
        "llm": {"postgres", "mcp"},
        "mcp": {"qdrant", "seaweedfs"},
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


def test_backend_has_no_provider_keys_by_any_name() -> None:
    forbidden = re.compile(r"OPENROUTER|LANGFUSE|QDRANT|IMAGE_BANK|_API_KEY$|MCP_")
    keys = set(env_mapping(SERVICES["backend"]))
    assert {k for k in keys if forbidden.search(k)} == set()


def test_llm_has_no_qdrant_or_s3_access() -> None:
    keys = set(env_mapping(SERVICES["llm"]))
    assert {k for k in keys if k.startswith(("QDRANT", "S3_"))} == set()


def test_every_secret_is_used() -> None:
    used = set().union(*(env_refs(svc) for svc in SERVICES.values()))
    assert set(SECRET_ALLOWED) <= used, sorted(set(SECRET_ALLOWED) - used)


# ---------------------------------------------------------------- сети


def test_internal_networks() -> None:
    for net in ("data", "storage", "tools", "vectors"):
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


def test_every_service_network_is_declared() -> None:
    for name in SERVICES:
        assert networks_of(name) <= set(NETWORKS), name


# ---------------------------------------------------------------- порты


def test_only_browser_facing_services_publish_ports() -> None:
    publishing = {name for name, svc in SERVICES.items() if svc.get("ports")}
    assert publishing == {"frontend", "backend", "seaweedfs"}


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
