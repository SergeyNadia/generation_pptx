"""Клиент mcp → llm (сервис моделей за балансировщиком llm-lb, замечание п. 6).

На каждый запрос — свежий JWT mcp (aud=llm, scope llm): sub — владелец, ctx — run_id, шаг и
бюджет, который mcp получил от backend при проверке прав. Тело запроса контекста не содержит,
поэтому вызывающий не может подменить ни владельца, ни бюджет.
"""

from typing import Any

import httpx
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.gateway_api import SCOPE_LLM
from pptxgen_contracts.llm_api import (
    ChatResponse,
    EncodeResponse,
    ErrorBody,
    RunInfo,
    TokensResponse,
    UsageSummary,
)


class LlmError(Exception):
    """Ошибка llm с кодом (budget_exceeded, rate_limited, provider_error, …)."""

    def __init__(self, code: str, message: str, status: int = 502) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status


class LlmClient:
    def __init__(
        self,
        base_url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 180.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.signer = signer
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    def headers(self, run: RunInfo) -> dict[str, str]:
        context = {"run_id": run.run_id, "budget_usd": str(run.budget_usd), "step": run.step}
        return self.signer.header("llm", run.owner_id, scope=[SCOPE_LLM], context=context)

    async def _request(
        self, method: str, path: str, run: RunInfo, body: dict[str, Any] | None = None
    ) -> Any:
        response = await self.raw(method, path, run, body)
        if response.status_code >= 400:
            raise error_from(response)
        return response.json()

    async def raw(
        self, method: str, path: str, run: RunInfo, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        try:
            return await self.client.request(method, path, json=body, headers=self.headers(run))
        except httpx.TimeoutException as error:
            raise LlmError("llm_timeout", "llm не ответил вовремя", 504) from error
        except httpx.HTTPError as error:
            raise LlmError("llm_unavailable", type(error).__name__, 503) from error

    async def chat(self, run: RunInfo, body: dict[str, Any]) -> ChatResponse:
        return ChatResponse.model_validate(await self._request("POST", "/v1/chat", run, body))

    async def tokens(self, run: RunInfo, role: str, texts: list[str]) -> TokensResponse:
        data = await self._request("POST", "/v1/tokens", run, {"role": role, "texts": texts})
        return TokensResponse.model_validate(data)

    async def encode(
        self, run: RunInfo, texts: list[str], mode: str, kinds: list[str]
    ) -> EncodeResponse:
        body = {"texts": texts, "mode": mode, "kinds": kinds}
        return EncodeResponse.model_validate(await self._request("POST", "/v1/encode", run, body))

    async def usage(self, run: RunInfo) -> UsageSummary:
        return UsageSummary.model_validate(await self._request("GET", "/v1/usage", run))

    async def finish(self, run: RunInfo) -> UsageSummary:
        return UsageSummary.model_validate(await self._request("POST", "/v1/runs/finish", run))

    async def health(self) -> dict[str, Any]:
        """/health llm: статусы ролей и деплойментов (без авторизации, без секретов)."""
        try:
            response = await self.client.get("/health", timeout=5)
            return dict(response.json())
        except (httpx.HTTPError, ValueError) as error:
            return {"status": "fail", "checks": {"llm": f"fail: {type(error).__name__}"}}


def error_from(response: httpx.Response) -> LlmError:
    try:
        body = ErrorBody.model_validate(response.json())
    except ValueError:
        body = ErrorBody(code="llm_error", message=response.text[:200])
    return LlmError(body.code, body.message, response.status_code)
