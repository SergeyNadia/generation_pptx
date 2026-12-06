"""Реестр ролей моделей: роль → base_url, модель, ключ, параметры, требования (раздел 5.2)."""

from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr

from llm_service.settings import Settings


@dataclass(frozen=True)
class RoleConfig:
    name: str
    base_url: str
    model: str
    api_key: SecretStr = field(repr=False)
    temperature: float
    max_tokens: int
    min_context: int
    needs_tools: bool
    needs_structured: bool

    @property
    def configured(self) -> bool:
        return bool(self.model)

    @property
    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url


# Требования из таблицы «Модели по ролям» (раздел 5.2).
ROLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "orchestrator": {
        "temperature": 0.2,
        "max_tokens": 4000,
        "min_context": 16_000,
        "needs_tools": True,
        "needs_structured": True,
    },
    "slide-writer": {
        "temperature": 0.4,
        "max_tokens": 1500,
        "min_context": 16_000,
        "needs_tools": False,
        "needs_structured": True,
    },
    "judge": {  # температура 0: оценки воспроизводимы
        "temperature": 0.0,
        "max_tokens": 2000,
        "min_context": 16_000,
        "needs_tools": False,
        "needs_structured": True,
    },
    "embeddings": {
        "temperature": 0.0,
        "max_tokens": 0,
        "min_context": 0,
        "needs_tools": False,
        "needs_structured": False,
    },
}


def build_roles(settings: Settings) -> dict[str, RoleConfig]:
    shared_key = settings.openrouter_api_key
    roles: dict[str, RoleConfig] = {}
    for name, defaults in ROLE_DEFAULTS.items():
        prefix = name.replace("-", "_")
        key: SecretStr = getattr(settings, f"{prefix}_api_key")
        roles[name] = RoleConfig(
            name=name,
            base_url=str(getattr(settings, f"{prefix}_base_url")).rstrip("/"),
            model=str(getattr(settings, f"{prefix}_model")).strip(),
            api_key=key if key.get_secret_value() else shared_key,
            **defaults,
        )
    return roles


def capability_problems(role: RoleConfig, info: dict[str, Any]) -> list[str]:
    """Сверка метаданных модели у провайдера с требованиями роли."""
    problems: list[str] = []
    context = info.get("context_length")
    if isinstance(context, int) and context < role.min_context:
        problems.append(f"контекст {context} < {role.min_context}")
    params = info.get("supported_parameters")
    if isinstance(params, list):
        if role.needs_tools and "tools" not in params:
            problems.append("нет tool calling")
        if role.needs_structured and not {"structured_outputs", "response_format"} & set(params):
            problems.append("нет structured output")
    return problems
