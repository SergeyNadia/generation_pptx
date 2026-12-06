"""Этап 4b: закреплённые зависимости Docling согласованы с uv.lock и не тянут CUDA."""

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REQUIREMENTS = REPO / "services/mcp/requirements-docling.txt"
DOCKERFILE = REPO / "services/mcp/Dockerfile"


def pinned() -> dict[str, str]:
    result = {}
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, version = line.partition("==")
            assert version, f"версия не закреплена: {line}"
            result[name.lower().replace("_", "-")] = version
    return result


def locked(root: str = "pptxgen-mcp") -> dict[str, str]:
    """Версии из uv.lock, которые попадают в образ сервиса root (его замыкание зависимостей).

    Образы llm и mcp собираются отдельно: общий uv.lock может держать для llm другую версию
    пакета (например, huggingface-hub для fastembed), и в образ mcp она не попадает.
    """
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"].lower(): p for p in lock["package"]}
    seen: set[str] = set()
    stack = [root]
    while stack:
        name = stack.pop()
        if name in seen or name not in packages:
            continue
        seen.add(name)
        stack.extend(d["name"].lower() for d in packages[name].get("dependencies", []))
    return {name: packages[name].get("version", "") for name in seen}


def test_no_cuda_or_torch_in_requirements() -> None:
    names = set(pinned())
    assert not {n for n in names if n.startswith("nvidia-")}
    assert not names & {"torch", "torchvision", "triton"}
    assert "docling" in names


def test_mcp_closure_is_computed() -> None:
    closure = locked()
    assert {"pptxgen-mcp", "pptxgen-contracts", "qdrant-client", "mcp"} <= set(closure)
    assert "fastembed" not in closure  # модели векторов — в llm, не в mcp


def test_versions_match_uv_lock() -> None:
    lock = locked()
    conflicts = {
        name: (version, lock[name])
        for name, version in pinned().items()
        if name in lock and lock[name] != version
    }
    assert conflicts == {}, f"расходятся с uv.lock: {conflicts}"


def test_dockerfile_installs_cpu_torch_and_models() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"ARG TORCH_INDEX=https://download\.pytorch\.org/whl/cpu", text)
    assert "requirements-docling.txt" in text
    assert "docling-tools models download layout tableformer" in text
    assert "tesseract-ocr-rus" in text
