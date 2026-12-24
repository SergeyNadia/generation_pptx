"""Этап 12: версия одна во всех пакетах, в CHANGELOG и в lock-файлах (её сверяет и release)."""

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYPROJECTS = [
    "pyproject.toml",
    "libs/contracts/pyproject.toml",
    "backend/pyproject.toml",
    "llm/pyproject.toml",
    "models/pyproject.toml",
    "mcp/pyproject.toml",
]


def version() -> str:
    return str(
        tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    )


def test_single_version_everywhere() -> None:
    expected = version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", expected)
    for path in PYPROJECTS:
        assert (
            tomllib.loads((ROOT / path).read_text(encoding="utf-8"))["project"]["version"]
            == expected
        ), path
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == lock["version"] == expected


def test_changelog_top_entry_is_current_version() -> None:
    entries = re.findall(
        r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$",
        (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"),
        re.M,
    )
    assert entries
    assert entries[0] == version()


def test_lock_files_present_and_frozen() -> None:
    assert (ROOT / "uv.lock").is_file()
    assert (ROOT / "frontend/package-lock.json").is_file()
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "uv sync --all-packages --frozen" in ci
    assert "npm ci" in ci
