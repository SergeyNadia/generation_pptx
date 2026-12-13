"""Завершение задачи в llm (схема 3.5): render_preview и check_pptx в mcp, замечания версии."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from llm_engine.core.finish import Finisher
from llm_engine.fakes import FakeServices
from llm_engine.ports import RunContext, ServiceError
from pptxgen_contracts.storage_keys import version_key

OWNER = "alice"


def setup(slides: int = 2) -> tuple[Finisher, FakeServices, RunContext, dict[str, Any]]:
    services = FakeServices()
    version_id = uuid.uuid4()
    key = version_key(OWNER, uuid.uuid4(), version_id)
    services.decks[key] = [{"title": f"С{n}", "texts": [], "notes": ""} for n in range(slides)]
    ctx = RunContext(OWNER, uuid.uuid4(), uuid.uuid4(), Decimal("0.2"), step="finish")
    version = {"id": str(version_id), "file_key": key, "slide_count": slides, "warnings": []}
    return Finisher(services), services, ctx, version


def test_finisher_renders_and_checks_previews() -> None:
    finisher, services, ctx, version = setup()
    result = finisher.finish(ctx, version, "generate")
    assert (result["preview_count"], result["warnings"]) == (2, [])
    assert [c[1] for c in services.calls] == ["render_preview", "check_pptx"]
    assert services.calls[1][2]["previews"][0].endswith("/001.png")


def test_finisher_rejects_foreign_preview_keys() -> None:
    finisher, services, ctx, version = setup()
    services._tool_render_preview = lambda c, key, width_px=1280: {  # type: ignore[method-assign]
        "keys": ["previews/bob/x/001.png"]
    }
    result = finisher.finish(ctx, version, "generate")
    assert result["preview_count"] == 0
    assert any("ключи не совпадают" in w for w in result["warnings"])


def test_render_failure_is_warning_not_error() -> None:
    finisher, services, ctx, version = setup()
    services.tool_errors["render_preview"] = ServiceError("tool_error", "LibreOffice: timeout")
    result = finisher.finish(ctx, version, "generate")
    assert result["preview_count"] == 0
    assert result["warnings"][0].startswith("превью не построено")


def test_scenario_3_slides_without_sources_are_reported() -> None:
    finisher, _, ctx, version = setup()
    result = finisher.finish(ctx, version, "from_docs", sources=[])
    assert result["warnings"] == ["слайды без привязки к чанкам документов: [2]"]
    linked = finisher.finish(ctx, version, "from_docs", sources=[[2, str(uuid.uuid4()), 0.9]])
    assert linked["warnings"] == []


@pytest.mark.parametrize("scenario", ["generate", "edit"])
def test_sources_not_required_outside_scenario_3(scenario: str) -> None:
    finisher, _, ctx, version = setup()
    assert finisher.finish(ctx, version, scenario)["warnings"] == []
