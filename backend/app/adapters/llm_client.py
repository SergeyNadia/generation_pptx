"""HttpLlmClient — реализация порта LlmClient: backend → llm (llm-lb), карта уровня 1.

Каждый запрос несёт свежий JWT (Ed25519): iss — backend или worker, aud — llm, sub — owner_id
из JWT пользователя, ctx — run_id, job_id и бюджет запуска. Запуск задачи (POST /v1/jobs)
отвечает потоком NDJSON: этапы, итоги Quality Gate, в конце result или error. Пока задача
идёт, llm шлёт heartbeat, поэтому таймаут чтения — между событиями, а не на всю задачу.
"""

import json
from collections.abc import Iterator
from typing import Any

import httpx
from pptxgen_contracts import ServiceTokenSigner
from pptxgen_contracts.engine_api import (
    SCOPE_JOBS,
    SCOPE_SCAN,
    JobEvent,
    JobRequest,
    ScanResult,
)

from app.core.ports import LlmServiceError, RunContext


class HttpLlmClient:
    def __init__(
        self,
        url: str,
        signer: ServiceTokenSigner,
        timeout_s: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.signer = signer
        self.http = httpx.Client(
            base_url=self.url,
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            transport=transport,
        )

    def close(self) -> None:
        self.http.close()

    def headers(self, ctx: RunContext, scope: str) -> dict[str, str]:
        context = {
            "run_id": str(ctx.run_id),
            "job_id": str(ctx.job_id),
            "budget_usd": str(ctx.budget_usd),
            "step": ctx.step[:120],
        }
        return self.signer.header("llm", ctx.owner_id, scope=[scope], context=context)

    def scan(self, ctx: RunContext, key: str) -> ScanResult:
        try:
            response = self.http.post(
                "/v1/tools/scan_file", json={"key": key}, headers=self.headers(ctx, SCOPE_SCAN)
            )
        except httpx.HTTPError as error:
            raise LlmServiceError("llm_unavailable", type(error).__name__) from error
        if response.status_code >= 400:
            raise error_from(response.status_code, response.content)
        return ScanResult.model_validate(response.json())

    def run_job(self, ctx: RunContext, request: JobRequest) -> Iterator[JobEvent]:
        body = request.model_dump(mode="json")
        try:
            with self.http.stream(
                "POST", "/v1/jobs", json=body, headers=self.headers(ctx, SCOPE_JOBS)
            ) as response:
                if response.status_code >= 400:
                    raise error_from(response.status_code, response.read())
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    event = JobEvent.model_validate_json(line)
                    if event.type == "status" and event.stage == "heartbeat":
                        continue
                    yield event
        except httpx.HTTPError as error:
            raise LlmServiceError("llm_unavailable", type(error).__name__) from error


def error_from(status: int, content: bytes) -> LlmServiceError:
    try:
        body: Any = json.loads(content)
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    detail = body.get("detail")
    code = str(body.get("code") or ("busy" if status == 503 else "llm_error"))
    message = str(body.get("message") or detail or content[:300].decode(errors="ignore"))
    return LlmServiceError(code, message, status)
