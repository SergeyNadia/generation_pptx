"""Принятые уязвимости зависимостей (docs/security.md, LLM03): исключения pip-audit описаны,
а условия, при которых уязвимый код у нас не вызывается, по-прежнему верны."""

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CODE = (
    "libs/contracts/pptxgen_contracts",
    "backend/app",
    "llm/llm_engine",
    "models/models_service",
    "mcp/mcp_service",
)
# orjson вызывают: он сам, клиент LangGraph Server, PostgresStore, LangSmith, ORJSONResponse;
# pillow (CVE-2026-137940) — ImageMath
FORBIDDEN = re.compile(
    r"\b(orjson|langgraph_sdk|langsmith|RemoteGraph|ORJSONResponse|ImageMath)\b"
    r"|langgraph\.(store\.postgres|pregel\.remote)"
)
TRACING = re.compile(r"\b(LANGSMITH|LANGCHAIN)_\w+")


def test_ignored_vulns_are_documented() -> None:
    workflow = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    ignored = set(re.findall(r"--ignore-vuln (\S+)", workflow))
    assert ignored
    documented = (REPO / "docs/security.md").read_text(encoding="utf-8")
    assert {v for v in ignored if v not in documented} == set()


def test_vulnerable_code_is_not_used() -> None:
    found = [
        f"{path.relative_to(REPO)}: {match.group(0)}"
        for folder in CODE
        for path in sorted((REPO / folder).rglob("*.py"))
        for match in FORBIDDEN.finditer(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_langsmith_tracing_is_not_configured() -> None:
    files = [REPO / "compose.yaml", REPO / ".env.example", *REPO.glob("*/docker/Dockerfile")]
    assert [f.name for f in files if TRACING.search(f.read_text(encoding="utf-8"))] == []


def test_orjson_is_only_in_llm() -> None:
    """qdrant-client в mcp разбирает ответы через orjson, если он установлен."""
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p for p in lock["package"]}

    def closure(root: str) -> set[str]:
        seen: set[str] = set()
        stack = [root]
        while stack:
            name = stack.pop()
            if name not in seen and name in packages:
                seen.add(name)
                stack.extend(d["name"] for d in packages[name].get("dependencies", []))
        return seen

    assert "orjson" in closure("pptxgen-llm")
    for service in ("pptxgen-backend", "pptxgen-models", "pptxgen-mcp"):
        assert "orjson" not in closure(service), service
    docling = (REPO / "mcp/requirements-docling.txt").read_text(encoding="utf-8")
    assert "orjson" not in docling
