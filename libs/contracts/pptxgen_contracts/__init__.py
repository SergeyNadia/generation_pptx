"""Общие контракты API pptxgen.

Единственная общая папка вне папок сервисов (раздел 7.1): схемы запросов и ответов,
которыми обмениваются backend, llm, models и mcp, чтобы они не расходились, и JWT между сервисами.
"""

from pptxgen_contracts.health import HealthResponse, HealthStatus
from pptxgen_contracts.service_auth import (
    ProtectedPath,
    ServiceAuthError,
    ServiceClaims,
    ServiceJwtMiddleware,
    ServiceTokenSigner,
    ServiceTokenVerifier,
    claims_from_scope,
    generate_keypair,
    parse_trusted_keys,
)

__version__ = "0.1.0"

__all__ = [
    "HealthResponse",
    "HealthStatus",
    "ProtectedPath",
    "ServiceAuthError",
    "ServiceClaims",
    "ServiceJwtMiddleware",
    "ServiceTokenSigner",
    "ServiceTokenVerifier",
    "__version__",
    "claims_from_scope",
    "generate_keypair",
    "parse_trusted_keys",
]
