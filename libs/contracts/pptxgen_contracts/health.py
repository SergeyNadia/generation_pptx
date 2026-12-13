"""Единый формат ответа /health для всех Python-сервисов."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

HealthStatus = Literal["ok", "degraded", "fail"]


class HealthResponse(BaseModel):
    """Ответ /health. `checks` — состояние зависимостей (заполняется с этапа 1)."""

    model_config = ConfigDict(extra="forbid")

    status: HealthStatus
    service: Literal["backend", "llm", "models", "mcp"]
    version: str
    checks: dict[str, str] = Field(default_factory=dict)
