"""docker/entrypoint.sh: clamd стартует, если в образе есть базы сигнатур любого вида."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "docker/entrypoint.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="только Linux: sh")


def start(tmp_path: Path, files: list[str], mode: str = "clamav") -> tuple[list[str], str]:
    """Запустить entrypoint с подставными clamd и uvicorn; вернуть, что запустилось, и stderr."""
    database, binaries = tmp_path / "db", tmp_path / "bin"
    database.mkdir()
    binaries.mkdir()
    for name in files:
        (database / name).write_text("signatures")
    for name in ("clamd", "uvicorn"):
        program = binaries / name
        program.write_text(f"#!/bin/sh\necho {name}\n")
        program.chmod(0o755)
    env = {
        "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "CLAMAV_DB_DIR": str(database),
        "ANTIVIRUS_MODE": mode,
    }
    result = subprocess.run(
        ["sh", str(ENTRYPOINT)], env=env, capture_output=True, text=True, check=True, timeout=30
    )
    return result.stdout.split(), result.stderr


@pytest.mark.parametrize(
    "files",
    [
        ["main.cvd", "daily.cvd", "bytecode.cvd"],  # свежая загрузка: *.cld ещё нет
        ["daily.cld"],
        ["main.cvd", "daily.cld"],
    ],
)
def test_clamd_starts_with_any_database_kind(tmp_path: Path, files: list[str]) -> None:
    assert start(tmp_path, files)[0] == ["clamd", "uvicorn"]


def test_without_databases_server_starts_and_warns(tmp_path: Path) -> None:
    started, warning = start(tmp_path, ["freshclam.dat"])
    assert started == ["uvicorn"]
    assert "нет баз сигнатур" in warning


def test_signature_mode_does_not_need_clamd(tmp_path: Path) -> None:
    assert start(tmp_path, ["main.cvd"], mode="signature")[0] == ["uvicorn"]
