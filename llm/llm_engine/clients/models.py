"""Клиент сервиса models для llm (HTTP, JWT llm → models).

llm называет только роль; модель, ключ, реплика и провайдер — настройка models. В `ctx`
токена — owner_id, run_id, job_id, шаг и остаток бюджета запуска (вторая линия защиты в models:
нулевой остаток — к провайдеру не идём).
"""

from decimal import Decimal
from typing import Any

import httpx
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.gateway_api import SCOPE_MODELS
from pptxgen_contracts.models_api import (
    ChatResponse,
    EncodeResponse,
    TokensResponse,
    VectorKind,
)

from llm_engine.ports import BudgetExceededError, RunContext, ServiceError


class ModelsClient:
    def __init__(
        self,
        url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 180.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.signer = signer
        self.http = httpx.Client(base_url=self.url, timeout=timeout_s, transport=transport)

    def close(self) -> None:
        self.http.close()

    def headers(self, ctx: RunContext, budget_left: Decimal) -> dict[str, str]:
        context = {
            "run_id": str(ctx.run_id),
            "job_id": str(ctx.job_id),
            "budget_usd": str(max(budget_left, Decimal(0))),
            "step": ctx.step[:120],
        }
        return self.signer.header("models", ctx.owner_id, scope=[SCOPE_MODELS], context=context)

    def post(
        self, path: str, ctx: RunContext, budget_left: Decimal, body: dict[str, Any]
    ) -> httpx.Response:
        try:
            response = self.http.post(path, json=body, headers=self.headers(ctx, budget_left))
        except httpx.HTTPError as error:
            raise ServiceError("models_unavailable", type(error).__name__) from error
        if response.status_code >= 400:
            raise error_from(response)
        return response

    def chat(self, ctx: RunContext, budget_left: Decimal, body: dict[str, Any]) -> ChatResponse:
        return ChatResponse.model_validate(self.post("/v1/chat", ctx, budget_left, body).json())

    def tokens(self, ctx: RunContext, role: str, texts: list[str]) -> TokensResponse:
        body = {"role": role, "texts": texts}
        response = self.post("/v1/tokens", ctx, Decimal(1), body)
        return TokensResponse.model_validate(response.json())

    def encode(
        self,
        ctx: RunContext,
        budget_left: Decimal,
        texts: list[str],
        mode: str,
        kinds: list[VectorKind],
    ) -> EncodeResponse:
        body = {"texts": texts, "mode": mode, "kinds": kinds}
        return EncodeResponse.model_validate(self.post("/v1/encode", ctx, budget_left, body).json())

    def health(self) -> dict[str, Any]:
        try:
            response = self.http.get("/health")
            data = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise ServiceError("models_unavailable", type(error).__name__) from error
        return data if isinstance(data, dict) else {}


def error_from(response: httpx.Response) -> Exception:
    try:
        body = response.json()
    except ValueError:
        body = {}
    code = str(body.get("code") or "models_error") if isinstance(body, dict) else "models_error"
    message = str(body.get("message") or body.get("detail") or response.text[:300])
    if code == "budget_exceeded" or response.status_code == 402:
        return BudgetExceededError(message)
    return ServiceError(code, message, response.status_code)
