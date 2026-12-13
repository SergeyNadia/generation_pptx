"""Точки для Retriever mcp: векторы считает сервис models в процессе, как это делает llm."""

from mcp_service.retriever import KINDS_BY_STRATEGY
from models_service.provider import FakeProvider
from models_service.roles import build_roles
from models_service.service import ModelsService
from models_service.settings import Settings
from pptxgen_contracts.engine_api import RunInfo
from pptxgen_contracts.gateway_api import IndexPoint, QueryVectors


def run(step: str = "index") -> RunInfo:
    return RunInfo(run_id="run-golden", owner_id="alice", job_id="j", budget_usd="0.20", step=step)


def models(dense_dim: int = 256, colbert_dim: int = 64) -> ModelsService:
    """Сервис models в процессе: fake-кодировщики dense и ColBERT, настоящий BM25."""
    settings = Settings(llm_provider_mode="fake", dense_dim=dense_dim, colbert_dim=colbert_dim)
    return ModelsService(settings, build_roles(settings), FakeProvider())


async def points(
    service: ModelsService, texts: dict[str, str], job: str, document: str = "report"
) -> list[IndexPoint]:
    encoded = await service.encode(
        list(texts.values()), "document", ["dense", "sparse", "colbert"], run()
    )
    return [
        IndexPoint(
            chunk_id=chunk_id,
            job_id=job,
            document_id=document,
            ordinal=n,
            text=text,
            source="report.pdf",
            dense=(encoded.dense or [])[n],
            sparse=(encoded.sparse or [])[n],
            colbert=(encoded.colbert or [])[n],
        )
        for n, (chunk_id, text) in enumerate(texts.items())
    ]


async def query(service: ModelsService, text: str, strategy: str) -> QueryVectors:
    kinds = list(KINDS_BY_STRATEGY[strategy])
    encoded = await service.encode([text], "query", kinds, run("search"))  # type: ignore[arg-type]
    return QueryVectors(
        dense=encoded.dense[0] if encoded.dense else None,
        sparse=encoded.sparse[0] if encoded.sparse else None,
        colbert=encoded.colbert[0] if encoded.colbert else None,
    )
