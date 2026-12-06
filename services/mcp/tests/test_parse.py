"""Этап 4b: parse_document — предпроверка PDF, Docling в отдельном процессе, таймаут.

Тесты с настоящим Docling запускаются, если задан TEST_DOCLING_PYTHON (интерпретатор
с установленным Docling). PDF и картинки требуют моделей Docling (скачиваются при сборке
образа mcp) — без них разбор должен честно вернуть failed, а не упасть.
"""

import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp_service.parsing import ParseConfig, parse, precheck_pdf
from mcp_service.server import ServiceState, build_server
from mcp_service.storage import MemoryStorage

FIXTURES = Path(__file__).parent / "fixtures"
DOCLING = os.environ.get("TEST_DOCLING_PYTHON", "")
needs_docling = pytest.mark.skipif(not DOCLING, reason="нет TEST_DOCLING_PYTHON")
DOC_ID = str(uuid.uuid4())


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# ---------------------------------------------------------------- предпроверка PDF


def test_pdf_with_text_layer() -> None:
    result = precheck_pdf(fixture("report.pdf"), max_pages=300)
    assert result["ok"]
    assert result["pages"] == 1
    assert result["text_layer_chars"] > 20


def test_scan_without_text_layer() -> None:
    result = precheck_pdf(fixture("scan.pdf"), max_pages=300)
    assert result["ok"]
    assert result["text_layer_chars"] == 0  # Quality Gate отличит скан от текстового PDF


def test_broken_and_too_long_pdf() -> None:
    assert precheck_pdf(b"%PDF-1.7 garbage", 300) == {"ok": False, "reason": "broken"}
    assert precheck_pdf(fixture("report.pdf"), max_pages=0)["reason"] == "too_many_pages"


@pytest.mark.skipif(shutil.which("qpdf") is None, reason="нет qpdf")
def test_password_protected_pdf(tmp_path: Path) -> None:
    source, target = tmp_path / "in.pdf", tmp_path / "out.pdf"
    source.write_bytes(fixture("report.pdf"))
    subprocess.run(
        ["qpdf", "--encrypt", "user", "owner", "256", "--", str(source), str(target)], check=True
    )
    assert precheck_pdf(target.read_bytes(), 300) == {"ok": False, "reason": "encrypted"}


# ---------------------------------------------------------------- отказы без Docling


def config(python: str = DOCLING or "python3", timeout: float = 120) -> ParseConfig:
    return ParseConfig(python=python, artifacts="", timeout_s=timeout)


def test_rejections_before_docling() -> None:
    assert parse("uploads/u/j/a.xlsx", DOC_ID, b"x", config())[0]["reason"] == "unsupported_format"
    assert parse("uploads/u/j/a.pdf", DOC_ID, b"", config())[0]["reason"] == "empty"
    assert parse("uploads/u/j/a.pdf", DOC_ID, b"%PDF-1 x", config())[0]["reason"] == "broken"
    with pytest.raises(ValueError):
        parse("uploads/u/j/a.pdf", "not-a-uuid", fixture("report.pdf"), config())


async def test_hung_parser_is_killed(tmp_path: Path) -> None:
    slow = tmp_path / "slow-python"
    slow.write_text("#!/bin/sh\nsleep 60\n")
    slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
    storage = MemoryStorage()
    storage.objects["uploads/u/j/a.docx"] = fixture("report.docx")
    state = ServiceState(storage=storage, parse_config=config(str(slow), timeout=1))
    async with Client(build_server(state)) as client:
        result = await client.call_tool(
            "parse_document", {"key": "uploads/u/j/a.docx", "document_id": DOC_ID}
        )
    assert result.is_error
    assert "ProcessTimeoutError" in result.content[0].text


async def test_foreign_prefix_rejected() -> None:
    state = ServiceState(storage=MemoryStorage(), parse_config=config())
    async with Client(build_server(state)) as client:
        result = await client.call_tool(
            "parse_document", {"key": "versions/u/p/v.pptx", "document_id": DOC_ID}
        )
    assert result.is_error


# ---------------------------------------------------------------- настоящий Docling


async def call_parse(name: str) -> tuple[Any, MemoryStorage]:
    storage = MemoryStorage()
    key = f"uploads/owner1/job1/{name}"
    storage.objects[key] = fixture(name)
    state = ServiceState(storage=storage, parse_config=config())
    async with Client(build_server(state)) as client:
        result = await client.call_tool("parse_document", {"key": key, "document_id": DOC_ID})
    assert not result.is_error, result.content
    return result.structured_content, storage


@needs_docling
@pytest.mark.parametrize(("name", "tables"), [("report.docx", 1), ("page.html", 1)])
async def test_docling_parses_structured_documents(name: str, tables: int) -> None:
    answer, storage = await call_parse(name)
    assert answer["status"] == "ok"
    assert answer["parsed_key"] == f"parsed/owner1/{DOC_ID}.json"
    assert answer["stats"]["tables"] == tables
    assert answer["stats"]["cyrillic_ratio"] > 0.9
    document = json.loads(storage.objects[answer["parsed_key"]])
    assert document["schema_name"] == "DoclingDocument"
    texts = " ".join(t.get("text", "") for t in document["texts"])
    assert "Отчёт" in texts or "отчёт" in texts


@needs_docling
async def test_pdf_without_models_fails_gracefully() -> None:
    """В песочнице нет моделей layout: ответ failed с причиной, без падения сервиса."""
    answer, storage = await call_parse("report.pdf")
    if answer["status"] == "ok":  # модели есть (образ mcp) — разбор должен найти текст
        assert answer["stats"]["text_chars"] > 20
    else:
        assert (answer["status"], answer["reason"]) == ("failed", "parse_failed")
        assert storage.objects.keys() == {"uploads/owner1/job1/report.pdf"}


@needs_docling
async def test_elements_for_chunking() -> None:
    """Элементы: путь заголовков у абзаца, таблица — сеткой с числом строк шапки."""
    answer, storage = await call_parse("report.docx")
    assert answer["elements_key"] == f"parsed/owner1/{DOC_ID}.elements.json"
    data = json.loads(storage.objects[answer["elements_key"]])
    assert data["format"] == "pptxgen.elements/1"
    assert data["document_id"] == DOC_ID
    text = next(e for e in data["elements"] if e["type"] == "text")
    assert text["headings"] == ["Годовой отчёт 2026", "1. Итоги"]
    assert "Выручка выросла" in text["text"]
    table = next(e for e in data["elements"] if e["type"] == "table")
    assert table["rows"][0] == ["Год", "Выручка"]
    assert table["header_rows"] == 1
    assert answer["stats"]["elements"] == len(data["elements"])


def test_worker_elements_are_validated(tmp_path: Path) -> None:
    """Воркер — граница доверия: элементы неверного формата дают failed, а не мусор в parsed/."""
    fake = tmp_path / "fake-python"
    payload = {
        "status": "success",
        "document": {"schema_name": "DoclingDocument"},
        "stats": {},
        "elements": [{"type": "virus", "text": "x"}],
    }
    fake.write_text(f"#!/bin/sh\ncat > \"$3\" <<'EOF'\n{json.dumps(payload)}\nEOF\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    answer, document, elements = parse("uploads/u/j/a.docx", DOC_ID, b"x", config(str(fake)))
    assert (answer["status"], answer["reason"]) == ("failed", "parse_failed")
    assert document is None
    assert elements is None
