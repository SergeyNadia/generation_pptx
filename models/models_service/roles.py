"""Реестр ролей моделей: роль → деплойменты (base_url, модель, ключ), параметры, требования.

Замечание п. 6: у роли может быть несколько деплойментов — та же модель под разными ключами,
у разных провайдеров или разные модели одного уровня. Переменные роли принимают списки через
запятую (`ORCHESTRATOR_MODEL=a/m1,b/m2`); base_url и ключ — одно значение на все деплойменты
или столько же значений, сколько моделей. Нагрузку между ними делит `DeploymentPool` (routing.py).
"""

from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import SecretStr

from models_service.settings import Settings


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
    deployment: str = ""  # имя деплоймента в журнале и /health: «роль#номер»
    weight: int = 1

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


class RoleConfigError(ValueError):
    """Списки моделей, адресов и ключей роли не согласованы."""


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",")]


def build_pools(settings: Settings) -> dict[str, list[RoleConfig]]:
    """Роль → список деплойментов (первый — основной). Пустая модель — роль не настроена."""
    shared_key = settings.openrouter_api_key
    pools: dict[str, list[RoleConfig]] = {}
    for name, defaults in ROLE_DEFAULTS.items():
        prefix = name.replace("-", "_")
        models = [m for m in _split(str(getattr(settings, f"{prefix}_model"))) if m] or [""]
        urls = _split(str(getattr(settings, f"{prefix}_base_url")))
        key_setting: SecretStr = getattr(settings, f"{prefix}_api_key")
        keys = _split(key_setting.get_secret_value())
        weights = _split(str(getattr(settings, f"{prefix}_weights", "") or ""))
        count = len(models)
        for label, values in (("BASE_URL", urls), ("API_KEY", keys)):
            if len(values) not in (1, count):
                raise RoleConfigError(
                    f"{prefix.upper()}_{label}: одно значение или {count} — по числу моделей"
                )
        pool = []
        for index, model in enumerate(models):
            key = keys[index if len(keys) > 1 else 0]
            weight = weights[index] if index < len(weights) and weights[index] else "1"
            pool.append(
                RoleConfig(
                    name=name,
                    base_url=urls[index if len(urls) > 1 else 0].rstrip("/"),
                    model=model,
                    api_key=SecretStr(key) if key else shared_key,
                    deployment=f"{name}#{index}",
                    weight=max(int(weight), 1),
                    **defaults,
                )
            )
        pools[name] = pool
    return pools


def build_roles(settings: Settings) -> dict[str, RoleConfig]:
    """Основной (первый) деплоймент каждой роли."""
    return {name: pool[0] for name, pool in build_pools(settings).items()}


def with_model(role: RoleConfig, model: str) -> RoleConfig:
    return replace(role, model=model)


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
