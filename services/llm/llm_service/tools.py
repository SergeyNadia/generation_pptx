"""Вызов инструментов mcp: llm — единственный клиент mcp (раздел 2.4, п. 5).

Передаются ключи файлов, а не байты: mcp сам читает и пишет SeaweedFS по ключу.
Каждый вызов — отдельная сессия Streamable HTTP (сервер mcp работает без состояния).
"""

import json
from typing import Any, Protocol

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

# Инструменты, которые backend может вызвать через /v1/tools/{name}.
# index_chunks и search_chunks вызываются только изнутри llm (/v1/index, /v1/search).
PUBLIC_TOOLS = frozenset({"scan_file", "parse_document", "render_preview", "find_image"})


class ToolError(Exception):
    code = "tool_error"


class ToolCaller(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def result_payload(result: Any) -> dict[str, Any]:
    """Структурированный результат инструмента MCP или JSON из текстового блока.

    В MCP SDK 2.x поля CallToolResult называются is_error и structured_content.
    """
    if getattr(result, "is_error", False):
        texts = [getattr(block, "text", "") for block in getattr(result, "content", [])]
        raise ToolError(" ".join(t for t in texts if t)[:500] or "ошибка инструмента")
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        inner = structured.get("result")
        return inner if isinstance(inner, dict) and len(structured) == 1 else structured
    for block in getattr(result, "content", []):
        text = getattr(block, "text", None)
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                return {"text": text}
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    return {}


class McpToolCaller:
    def __init__(self, url: str, token: str, timeout_s: float) -> None:
        self.url = url
        self.token = token
        self.timeout_s = timeout_s

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        http_client = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=self.timeout_s,
        )
        try:
            async with (
                http_client,
                Client(
                    streamable_http_client(self.url, http_client=http_client),
                    read_timeout_seconds=self.timeout_s,
                ) as client,
            ):
                result = await client.call_tool(name, arguments)
        except ToolError:
            raise
        except (httpx2.HTTPError, OSError) as error:
            raise ToolError(f"mcp недоступен: {type(error).__name__}") from error
        except Exception as error:  # протокольные ошибки MCP и т. п.
            raise ToolError(f"mcp: {type(error).__name__}: {str(error)[:200]}") from error
        return result_payload(result)


class LocalToolCaller:
    """Вызов инструментов MCP-сервера в процессе (тесты, режим внедрения C)."""

    def __init__(self, server: Any) -> None:
        self.server = server

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with Client(self.server) as client:
                result = await client.call_tool(name, arguments)
        except Exception as error:
            raise ToolError(f"mcp: {type(error).__name__}: {str(error)[:200]}") from error
        return result_payload(result)
