"""Этап 0: единый .env, Dockerfile с закреплёнными образами, игнор-файлы, структура папок."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
VAR_RE = re.compile(r"\$\{([A-Z0-9_]+)(?:[:?-][^}]*)?\}")
SERVICE_DIRS = [
    "frontend", "backend", "llm", "models", "mcp", "lb", "redis", "postgres", "qdrant", "seaweedfs",
]  # fmt: skip
PYTHON_SERVICES = ["backend", "llm", "mcp"]


def env_example_keys() -> set[str]:
    keys = set()
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.add(line.split("=", 1)[0])
    return keys


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def compose_refs() -> set[str]:
    """Переменные ${VAR} из значений compose.yaml (комментарии не считаются)."""
    compose = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))
    return {var for text in _strings(compose) for var in VAR_RE.findall(text)}


def test_env_example_covers_compose() -> None:
    missing = compose_refs() - env_example_keys()
    assert missing == set(), f"нет в .env.example: {sorted(missing)}"


def test_env_example_has_no_unused_keys() -> None:
    unused = env_example_keys() - compose_refs()
    assert unused == set(), f"не используются в compose.yaml: {sorted(unused)}"


def test_env_example_has_no_real_secrets() -> None:
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    for line in text.splitlines():
        name = line.split("=", 1)[0]
        if name.endswith("_TOKENS"):  # число токенов (CHUNK_MAX_TOKENS), а не токен доступа
            continue
        if re.match(r"^[A-Z_]*(KEY|SECRET|PASSWORD|TOKEN)[A-Z_]*=", line):
            value = line.split("=", 1)[1]
            assert value in ("", "change-me"), f"похоже на настоящий секрет: {line.split('=')[0]}"


def test_dotenv_is_ignored() -> None:
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in gitignore
    assert "!.env.example" in gitignore
    dockerignore = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in dockerignore


def test_shell_scripts_keep_lf_line_endings() -> None:
    attributes = (REPO / ".gitattributes").read_text(encoding="utf-8")
    assert re.search(r"^\*\.sh\s+text\s+eol=lf", attributes, re.MULTILINE)
    for script in REPO.glob("*/docker/**/*.sh"):
        assert b"\r\n" not in script.read_bytes(), f"CRLF в {script}"


@pytest.mark.parametrize("service", SERVICE_DIRS)
def test_dockerfile_images_are_pinned(service: str) -> None:
    dockerfile = (REPO / service / "docker" / "Dockerfile").read_text(encoding="utf-8")
    args = dict(re.findall(r"^ARG\s+(\w+)=(\S+)", dockerfile, re.MULTILINE))
    images = re.findall(r"^FROM\s+(\S+)", dockerfile, re.MULTILINE)
    images += re.findall(r"COPY\s+--from=(\S+/\S+)\s", dockerfile)
    assert images, "нет FROM"
    for image in images:
        image = re.sub(r"\$\{(\w+)\}", lambda m: args.get(m.group(1), m.group(0)), image)
        if image in ("build", "deps", "runtime") or "$" in image:
            continue
        assert ":" in image.split("/")[-1], f"{service}: образ без тега {image}"
        assert not image.endswith(":latest"), f"{service}: :latest в {image}"


@pytest.mark.parametrize("service", PYTHON_SERVICES)
def test_python_images_run_as_non_root(service: str) -> None:
    dockerfile = (REPO / service / "docker" / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", dockerfile, re.MULTILINE)
    assert users, f"{service}: нет USER"
    assert users[-1].split(":")[0] not in ("root", "0")


def test_workspace_packages_rebuild_on_code_change() -> None:
    """Без cache-keys uv (и кэш сборки в Dockerfile) отдаёт старое колесо локального пакета:
    так в образ backend однажды не попал новый модуль pptxgen_contracts.parsed."""
    import tomllib

    for path in ("libs/contracts", "backend", "llm", "mcp"):
        data = tomllib.loads((REPO / path / "pyproject.toml").read_text(encoding="utf-8"))
        keys = data["tool"]["uv"]["cache-keys"]
        assert {"file": "**/*.py"} in keys, path


def test_layout_one_folder_per_service_with_docker_dockerfile() -> None:
    """Структура преподавателя: код сервиса — в своей папке в корне, Dockerfile — в
    <сервис>/docker/, compose один — compose.yaml."""
    compose = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        build = service["build"]
        context = (REPO / build["context"]).resolve()
        dockerfile = (context / build.get("dockerfile", "Dockerfile")).resolve()
        assert dockerfile.is_file(), f"{name}: нет {dockerfile}"
        relative = dockerfile.relative_to(REPO)
        assert relative.parts[1:] == ("docker", "Dockerfile"), f"{name}: {relative}"
        assert relative.parts[0] in SERVICE_DIRS, f"{name}: {relative}"
    for folder in SERVICE_DIRS:
        assert (REPO / folder / "docker" / "Dockerfile").is_file(), folder
    assert not (REPO / "services").exists()
    composes = [
        p.name for p in REPO.iterdir() if "compose" in p.name and p.suffix in (".yml", ".yaml")
    ]
    assert composes == ["compose.yaml"], composes


def test_service_folders_do_not_shadow_installed_packages() -> None:
    """Папки mcp/ и redis/ в корне совпадают по имени с пакетами MCP SDK и клиента Redis.
    Без __init__.py это лишь кандидаты в namespace-пакет, и Python берёт установленный пакет."""
    for folder in SERVICE_DIRS:
        assert not (REPO / folder / "__init__.py").exists(), folder
