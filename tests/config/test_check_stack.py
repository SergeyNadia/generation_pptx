"""Скрипт scripts/check_stack.py согласован с compose.yaml и работает на пробах."""

import importlib.util
import json
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_stack", REPO / "scripts/check_stack.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # нужно для @dataclass внутри скрипта
    spec.loader.exec_module(module)
    return module


check_stack = load_script()
COMPOSE: dict[str, Any] = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))


def networks_of(name: str) -> set[str]:
    return set(COMPOSE["services"][name].get("networks") or [])


def test_expected_services_match_compose() -> None:
    assert set(COMPOSE["services"]) == check_stack.EXPECTED_SERVICES


def test_balancer_checks_match_compose() -> None:
    for source, url, upstream in check_stack.BALANCERS:
        balancer = url.split("//")[1].split(":")[0]
        assert networks_of(source) & networks_of(balancer), (source, balancer)
        assert COMPOSE["services"][balancer]["environment"]["LB_UPSTREAM_HOST"] == upstream
    assert {u for _, _, u in check_stack.BALANCERS} == {"backend", "llm", "mcp", "models"}


def test_scaled_services_match_compose() -> None:
    scaled = {n for n, s in COMPOSE["services"].items() if (s.get("deploy") or {}).get("replicas")}
    assert scaled == check_stack.SCALED


@pytest.mark.parametrize("probe", check_stack.PROBES, ids=lambda p: p.label)
def test_probe_expectation_matches_compose_networks(probe: Any) -> None:
    if (probe.host, probe.port) == check_stack.INTERNET:
        has_egress = bool({"egress", "models-egress"} & networks_of(probe.source))
        assert probe.expect_open == has_egress
    else:
        shared = networks_of(probe.source) & networks_of(probe.host)
        assert probe.expect_open == bool(shared)


@pytest.mark.parametrize(
    "stdout",
    [
        '{"Service":"backend","State":"running","Health":"healthy"}\n'
        '{"Service":"llm","State":"running","Health":"starting"}\n',
        json.dumps(
            [
                {"Service": "backend", "State": "running", "Health": "healthy"},
                {"Service": "llm", "State": "running", "Health": "starting"},
            ]
        ),
    ],
)
def test_compose_ps_parses_both_formats(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    def fake_run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(check_stack, "run", fake_run)
    rows = check_stack.compose_ps()
    assert [r["Service"] for r in rows] == ["backend", "llm"]


@pytest.fixture
def listening_port() -> Iterator[int]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    yield server.getsockname()[1]
    server.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_python_tcp_snippet(listening_port: int) -> None:
    code = check_stack.PY_TCP
    ok = subprocess.run([sys.executable, "-c", code, "127.0.0.1", str(listening_port)], check=False)
    closed = subprocess.run(
        [sys.executable, "-c", code, "127.0.0.1", str(free_port())], check=False
    )
    assert (ok.returncode, closed.returncode) == (0, 1)


@pytest.mark.skipif(shutil.which("node") is None, reason="node не установлен")
def test_node_tcp_snippet(listening_port: int) -> None:
    code = check_stack.NODE_TCP
    ok = subprocess.run(["node", "-e", code, "127.0.0.1", str(listening_port)], check=False)
    closed = subprocess.run(["node", "-e", code, "127.0.0.1", str(free_port())], check=False)
    assert (ok.returncode, closed.returncode) == (0, 1)
