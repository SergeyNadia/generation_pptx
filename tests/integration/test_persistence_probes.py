"""Этап 1: пробы сохранности данных из scripts/check_stack.py работают на настоящих сервисах.

Сами пробы на стеке выполняет `python scripts/check_stack.py --persistence full`
(запись метки → docker compose down → up → чтение метки).
"""

import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.integration
REPO = Path(__file__).resolve().parents[2]


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_stack_p", REPO / "scripts/check_stack.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_stack = load_script()


def run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, env={**os.environ, **env}, capture_output=True, text=True, check=False
    )


def test_postgres_probe(pg: Any) -> None:
    env = {
        "PGHOST": pg.host,
        "PGPORT": str(pg.port),
        "PGPASSWORD": pg.admin_password,
        "POSTGRES_USER": pg.admin_user,
    }
    marker = f"m'{uuid.uuid4().hex}"
    assert run(["sh", "-c", check_stack.PG_WRITE, "probe", marker], env).returncode == 0
    found = run(["sh", "-c", check_stack.PG_READ, "probe", marker], env)
    missing = run(["sh", "-c", check_stack.PG_READ, "probe", "nope"], env)
    assert (found.stdout.strip(), missing.stdout.strip()) == ("1", "0")


def test_s3_probe(s3: Any) -> None:
    env = {
        "S3_ENDPOINT": s3.endpoint,
        "S3_ACCESS_KEY": s3.access_key,
        "S3_SECRET_KEY": s3.secret_key,
        "S3_BUCKET": "pptxgen-test",
    }
    marker = uuid.uuid4().hex
    code = check_stack.S3_PROBE
    assert run([sys.executable, "-c", code, "write", marker], env).returncode == 0
    assert run([sys.executable, "-c", code, "check", marker], env).returncode == 0
    assert run([sys.executable, "-c", code, "check", "other"], env).returncode == 1


def test_qdrant_probe(qdrant: Any) -> None:
    env = {"QDRANT_URL": qdrant.url, "QDRANT_API_KEY": qdrant.api_key}
    marker = uuid.uuid4().hex
    code = check_stack.QDRANT_PROBE
    args = [sys.executable, "-W", "ignore", "-c", code]
    assert run([*args, "write", marker], env).returncode == 0
    assert run([*args, "check", marker], env).returncode == 0
    assert run([*args, "check", "other"], env).returncode == 1
