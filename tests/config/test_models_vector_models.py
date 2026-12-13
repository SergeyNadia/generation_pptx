"""Модели векторов согласованы между Settings models, .env.example, Dockerfile и fastembed."""

import re
from pathlib import Path

from fastembed import LateInteractionTextEmbedding
from models_service.settings import Settings

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = (REPO / "models/docker/Dockerfile").read_text(encoding="utf-8")


def env_example() -> dict[str, str]:
    values = {}
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key] = value
    return values


def test_colbert_model_defaults_agree() -> None:
    env = env_example()
    match = re.search(r"^ARG COLBERT_MODEL=(\S+)$", DOCKERFILE, re.MULTILINE)
    assert match
    assert Settings().colbert_model == env["COLBERT_MODEL"] == match.group(1)


def test_colbert_model_is_supported_with_expected_width_and_license() -> None:
    env = env_example()
    info = {m["model"]: m for m in LateInteractionTextEmbedding.list_supported_models()}
    model = info[env["COLBERT_MODEL"]]
    assert model["dim"] == int(env["COLBERT_DIM"]) == Settings().colbert_dim
    assert model["license"] in {"apache-2.0", "mit"}  # без некоммерческих лицензий
    assert "multilingual" in model["description"].lower()


def test_dimensions_agree_between_models_and_mcp_defaults() -> None:
    from mcp_service.settings import Settings as McpSettings

    env = env_example()
    assert Settings().dense_dim == McpSettings().dense_dim == int(env["DENSE_DIM"])
    assert Settings().colbert_dim == McpSettings().colbert_dim == int(env["COLBERT_DIM"])


def test_runtime_is_offline_with_baked_cache() -> None:
    assert "HF_HUB_OFFLINE=1" in DOCKERFILE
    assert f"FASTEMBED_CACHE={Settings().fastembed_cache}" in DOCKERFILE
    assert "COPY --from=models /opt/fastembed /opt/fastembed" in DOCKERFILE
