"""Общие контракты API pptxgen.

Единственная общая папка вне services/ (раздел 7.1): схемы запросов и ответов,
которыми обмениваются backend, llm и mcp, чтобы они не расходились.
"""

from pptxgen_contracts.health import HealthResponse, HealthStatus
from pptxgen_contracts.service_auth import (
    SERVICE_TOKEN_HEADER,
    ServiceTokenMiddleware,
    bearer_token_matches,
)

__version__ = "0.1.0"

__all__ = [
    "SERVICE_TOKEN_HEADER",
    "HealthResponse",
    "HealthStatus",
    "ServiceTokenMiddleware",
    "__version__",
    "bearer_token_matches",
]
