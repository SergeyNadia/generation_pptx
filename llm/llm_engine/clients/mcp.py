"""Клиент mcp для llm: инструменты MCP (Streamable HTTP) с JWT llm (схема 3.4).

Каждый вызов несёт свежий JWT (Ed25519): iss=llm, aud=mcp, sub=owner_id, scope «tools»
(у прогона оценки ещё «eval»), ctx — run_id, job_id и шаг. mcp проверяет токен, ключи файлов
и спрашивает доступ у backend. Ядро llm синхронное (задача идёт в потоке), клиент MCP —
асинхронный: каждый вызов — короткий цикл событий. Сервер mcp работает без состояния сессии,
поэтому реплики mcp за mcp-lb взаимозаменяемы.
"""

import asyncio
import concurrent.futures
import json
from collections.abc import Callable, Coroutine
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.gateway_api import SCOPE_EVAL, SCOPE_TOOLS, parse_tool_error

from llm_engine.ports import BudgetExceededError, RunContext, ServiceError

STATUS = {"forbidden": 403, "budget_exceeded": 402, "tool_error": 502}

HttpFactory = Callable[[dict[str, str]], httpx2.AsyncClient]


def run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Корутина из синхронного кода; внутри работающего цикла — в отдельном потоке."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class McpClient:
    def __init__(
        self,
        url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 300.0,
        *,
        eval_scope: bool = False,
        http_factory: HttpFactory | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.signer = signer
        self.timeout_s = timeout_s
        self.eval_scope = eval_scope
        self.http_factory = http_factory

    def with_eval_scope(self) -> "McpClient":
        return McpClient(
            self.url, self.signer, self.timeout_s, eval_scope=True, http_factory=self.http_factory
        )

    def token(self, ctx: RunContext) -> dict[str, str]:
        scope = [SCOPE_TOOLS, SCOPE_EVAL] if self.eval_scope else [SCOPE_TOOLS]
        context = {"run_id": str(ctx.run_id), "job_id": str(ctx.job_id), "step": ctx.step[:120]}
        return self.signer.header("mcp", ctx.owner_id, scope=scope, context=context)

    def _http(self, headers: dict[str, str]) -> httpx2.AsyncClient:
        if self.http_factory is not None:
            return self.http_factory(headers)
        return httpx2.AsyncClient(headers=headers, timeout=self.timeout_s)

    async def _call(
        self, headers: dict[str, str], name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        http = self._http(headers)
        try:
            async with (
                http,
                Client(
                    streamable_http_client(f"{self.url}/mcp", http_client=http),
                    read_timeout_seconds=self.timeout_s,
                ) as client,
            ):
                result = await client.call_tool(name, arguments)
        except (httpx2.HTTPError, OSError) as error:
            raise ServiceError("mcp_unavailable", type(error).__name__) from error
        except Exception as error:  # протокол MCP, 401 и т. п.
            raise ServiceError("mcp_error", f"{type(error).__name__}: {error}"[:300]) from error
        return payload(result)

    def call(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return run_sync(self._call(self.token(ctx), name, arguments))


def payload(result: Any) -> dict[str, Any]:
    """Структурированный результат инструмента или ошибка с кодом (forbidden, checks_failed…).

    В MCP SDK 2.x поля CallToolResult называются is_error и structured_content.
    """
    texts = [getattr(block, "text", "") for block in getattr(result, "content", [])]
    if getattr(result, "is_error", False):
        code, message = parse_tool_error(" ".join(t for t in texts if t))
        if code == "budget_exceeded":
            raise BudgetExceededError(message)
        raise ServiceError(code, message, STATUS.get(code, 502))
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        inner = structured.get("result")
        return inner if isinstance(inner, dict) and len(structured) == 1 else structured
    for text in texts:
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                return {"text": text}
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    return {}
