"""Провайдер моделей: HTTP к OpenAI-совместимому API (OpenRouter) и детерминированный fake.

Повторы — только при сетевой ошибке, 429 и 5xx (раздел 3.3), не больше LLM_MAX_RETRIES,
с паузой 0,5 · 2ⁿ с (или Retry-After, но не дольше 10 с). Невалидный JSON в content
не исправляется: backend сам проверяет ответ по схеме и повторяет вызов с текстом ошибки.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import httpx

from models_service.fake_schema import Hints, instance
from models_service.roles import RoleConfig
from models_service.tokens import estimate_messages, estimate_tokens


class ProviderError(Exception):
    code = "provider_error"
    http_status = 502

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ProviderTimeoutError(ProviderError):
    code = "provider_timeout"
    http_status = 504


class RateLimitedError(ProviderError):
    code = "rate_limited"
    http_status = 429


@dataclass
class ProviderResult:
    content: str | None
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal | None
    raw: dict[str, Any] = field(default_factory=dict)


class Provider(Protocol):
    async def chat(self, role: RoleConfig, body: dict[str, Any]) -> ProviderResult: ...
    async def list_models(self, role: RoleConfig) -> list[dict[str, Any]]: ...


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def parse_completion(data: dict[str, Any], role: RoleConfig) -> ProviderResult:
    if "error" in data and not data.get("choices"):
        raw_error = data["error"]
        error = raw_error if isinstance(raw_error, dict) else {"message": str(raw_error)}
        code = error.get("code")
        status: int | None = code if isinstance(code, int) else None
        raise ProviderError(str(error.get("message", "ошибка провайдера"))[:300], status)
    choices = data.get("choices") or []
    if not choices:
        raise ProviderError("в ответе провайдера нет choices")
    message = choices[0].get("message") or {}
    usage = data.get("usage") or {}
    return ProviderResult(
        content=message.get("content"),
        tool_calls=list(message.get("tool_calls") or []),
        finish_reason=choices[0].get("finish_reason"),
        model=str(data.get("model") or role.model),
        tokens_in=int(usage.get("prompt_tokens") or 0),
        tokens_out=int(usage.get("completion_tokens") or 0),
        cost_usd=_decimal(usage.get("cost")),
        raw=data,
    )


class HttpProvider:
    def __init__(
        self,
        timeout_s: float,
        max_retries: int,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.sleep = sleep
        self.client = httpx.AsyncClient(transport=transport, timeout=timeout_s)

    async def aclose(self) -> None:
        await self.client.aclose()

    def _headers(self, role: RoleConfig) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {role.api_key.get_secret_value()}"}
        if role.is_openrouter:
            headers["X-Title"] = "pptxgen"
        return headers

    async def chat(self, role: RoleConfig, body: dict[str, Any]) -> ProviderResult:
        payload = {**body, "model": role.model}
        if role.is_openrouter:
            payload["usage"] = {"include": True}  # стоимость вызова в ответе (usage.cost)
        url = f"{role.base_url}/chat/completions"
        last: ProviderError = ProviderError("провайдер не ответил")
        last_delay = 0.5
        for attempt in range(self.max_retries + 1):
            if attempt:
                await self.sleep(min(last_delay, 10.0))
            last_delay = 0.5 * 2**attempt
            try:
                response = await self.client.post(url, json=payload, headers=self._headers(role))
            except httpx.TimeoutException:
                last = ProviderTimeoutError(f"нет ответа за {self.timeout_s:.0f} с")
                continue
            except httpx.TransportError as error:
                last = ProviderError(f"сеть: {type(error).__name__}")
                continue
            if response.status_code == 429:
                last = RateLimitedError("провайдер ограничил частоту запросов", 429)
                last_delay = _retry_after(response, last_delay)
                continue
            if response.status_code >= 500:
                last = ProviderError(
                    f"провайдер вернул {response.status_code}", response.status_code
                )
                continue
            if response.status_code >= 400:
                raise ProviderError(_error_text(response), response.status_code)
            try:
                data = response.json()
            except ValueError as error:
                raise ProviderError("провайдер вернул не JSON") from error
            try:
                return parse_completion(data, role)
            except ProviderError as error:
                if error.status == 429 or (error.status or 0) >= 500:
                    last = error
                    continue
                raise
        raise last

    async def list_models(self, role: RoleConfig) -> list[dict[str, Any]]:
        response = await self.client.get(f"{role.base_url}/models", headers=self._headers(role))
        response.raise_for_status()
        data = response.json()
        return list(data.get("data", data if isinstance(data, list) else []))


def _retry_after(response: httpx.Response, default: float) -> float:
    try:
        return max(float(response.headers.get("retry-after", default)), 0.0)
    except ValueError:
        return default


def _error_text(response: httpx.Response) -> str:
    try:
        data = response.json()
        error = data.get("error", data)
        message = error.get("message") if isinstance(error, dict) else str(error)
    except ValueError:
        message = response.text
    return f"провайдер вернул {response.status_code}: {str(message)[:200]}"


class FakeProvider:
    """Ответы без сети и ключей: CI, разработка, e2e-тесты (LLM_PROVIDER_MODE=fake)."""

    async def chat(self, role: RoleConfig, body: dict[str, Any]) -> ProviderResult:
        messages = body.get("messages") or []
        last_user = next(
            (str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"), ""
        )
        hints = Hints(last_user)
        content: str | None = None
        tool_calls: list[dict[str, Any]] = []
        response_format = body.get("response_format") or {}
        forced = _forced_tool(body)
        if response_format.get("type") == "json_schema":
            schema = response_format.get("json_schema", {}).get("schema", {})
            content = json.dumps(instance(schema, hints), ensure_ascii=False)
        elif forced is not None:
            arguments = instance(forced.get("parameters") or {"type": "object"}, hints)
            tool_calls = [
                {
                    "id": "call_fake_1",
                    "type": "function",
                    "function": {"name": forced["name"], "arguments": json.dumps(arguments)},
                }
            ]
        else:
            content = f"[fake:{role.name}] {hints.request_text[:200]}".strip()
        return ProviderResult(
            content=content,
            tool_calls=tool_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            model=f"fake/{role.name}",
            tokens_in=estimate_messages(messages),
            tokens_out=estimate_tokens(content or json.dumps(tool_calls)),
            cost_usd=Decimal(0),
        )

    async def list_models(self, role: RoleConfig) -> list[dict[str, Any]]:
        return []


def _forced_tool(body: dict[str, Any]) -> dict[str, Any] | None:
    choice = body.get("tool_choice")
    tools = body.get("tools") or []
    if isinstance(choice, dict) and choice.get("type") == "function":
        name = choice.get("function", {}).get("name")
        for tool in tools:
            if tool.get("function", {}).get("name") == name:
                return dict(tool["function"])
    if choice == "required" and tools:
        return dict(tools[0].get("function", {}))
    return None
