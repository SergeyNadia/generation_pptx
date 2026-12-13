"""Защита от «своего» судьи и воспроизводимость (оценки и датасеты Langfuse ведёт mcp)."""

from models_service.main import judge_family_conflict, model_family
from models_service.roles import build_pools
from models_service.settings import Settings
from pydantic import SecretStr


def pools(**models: str) -> dict:  # type: ignore[type-arg]
    return build_pools(Settings(openrouter_api_key=SecretStr("k"), **models))


def test_judge_from_same_family_is_rejected() -> None:
    same = pools(slide_writer_model="openai/gpt-x-mini", judge_model="openai/gpt-x")
    assert "семейства" in (judge_family_conflict(same) or "")
    other = pools(slide_writer_model="openai/gpt-x-mini", judge_model="anthropic/claude-x")
    assert judge_family_conflict(other) is None
    assert judge_family_conflict(pools(slide_writer_model="openai/x")) is None  # судья не задан
    assert model_family("Qwen/qwen3") == "qwen"


def test_judge_family_checked_on_every_deployment() -> None:
    """Балансировщик может отдать запрос любому деплойменту: проверяются все."""
    mixed = pools(
        slide_writer_model="qwen/q1,openai/gpt-x-mini", judge_model="anthropic/c,openai/gpt-x"
    )
    assert "openai" in (judge_family_conflict(mixed) or "")


def test_judge_role_is_deterministic() -> None:
    assert pools(judge_model="anthropic/claude-x")["judge"][0].temperature == 0
