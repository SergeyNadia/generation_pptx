"""parse_document: Docling (+ OCR Tesseract) → DoclingDocument JSON в parsed/ (раздел 5.2).

Docling работает в отдельном процессе (docling_worker.py) с таймаутом и без сети: так
зависший разбор убивается, а модели берутся только из каталога, заполненного при сборке.
Предпроверка PDF (pypdfium2) до Docling: пароль, битый файл, число страниц, текстовый слой.
Отказы возвращаются как статус с причиной — их разбирает Quality Gate в backend.
"""

import json
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from pptxgen_contracts.parsed import ParsedElements
from pydantic import ValidationError

from mcp_service.procs import run_limited

WORKER = Path(__file__).with_name("docling_worker.py")
KIND_BY_EXTENSION = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
    ".html": "html",
    ".htm": "html",
    ".png": "png",
    ".jpg": "jpg",
    ".jpeg": "jpg",
}


class ParseError(RuntimeError):
    pass


@dataclass(frozen=True)
class ParseConfig:
    python: str
    artifacts: str
    timeout_s: float
    max_pages: int = 300
    threads: int = 2


def precheck_pdf(data: bytes, max_pages: int) -> dict[str, Any]:
    """Пароль, повреждение, страницы и текстовый слой PDF — без моделей и за доли секунды."""
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as error:
        reason = "encrypted" if "password" in str(error).lower() else "broken"
        return {"ok": False, "reason": reason}
    try:
        pages = len(document)
        if pages == 0:
            return {"ok": False, "reason": "empty"}
        if pages > max_pages:
            return {"ok": False, "reason": "too_many_pages", "pages": pages}
        text_chars = 0
        for index in range(min(pages, 20)):
            textpage = document[index].get_textpage()
            text_chars += len(textpage.get_text_range().strip())
            textpage.close()
        return {"ok": True, "pages": pages, "text_layer_chars": text_chars}
    finally:
        document.close()


def run_docling(data: bytes, kind: str, config: ParseConfig) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="parse-") as tmp:
        work = Path(tmp)
        source, target = work / f"input.{kind}", work / "output.json"
        source.write_bytes(data)
        run_limited(
            [config.python, str(WORKER), str(source), str(target), kind, config.artifacts],
            timeout_s=config.timeout_s,
            cwd=work,
            extra_env={
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "OMP_NUM_THREADS": str(config.threads),
                "OMP_THREAD_LIMIT": str(config.threads),
            },
        )
        if not target.exists():
            raise ParseError("Docling не записал результат")
        result: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
        return result


Parsed = tuple[dict[str, Any], dict[str, Any] | None, ParsedElements | None]


def parse(key: str, document_id: str, data: bytes, config: ParseConfig) -> Parsed:
    """Возвращает (ответ инструмента, DoclingDocument, элементы); при отказе — без документа."""
    uuid.UUID(document_id)
    extension = Path(key).suffix.lower()
    kind = KIND_BY_EXTENSION.get(extension)
    if kind is None:
        return {"status": "rejected", "reason": "unsupported_format"}, None, None
    if not data:
        return {"status": "rejected", "reason": "empty"}, None, None
    pre: dict[str, Any] = {}
    if kind == "pdf":
        pre = precheck_pdf(data, config.max_pages)
        if not pre["ok"]:
            answer = {"status": "rejected", "reason": pre["reason"], "pages": pre.get("pages")}
            return answer, None, None
    result = run_docling(data, kind, config)
    failed = {"status": "failed", "reason": "parse_failed", "errors": result.get("errors", [])}
    if result.get("status") not in ("success", "partial_success") or "document" not in result:
        return failed, None, None
    try:
        elements = ParsedElements(document_id=document_id, elements=result.get("elements", []))
    except ValidationError as error:  # воркер — граница доверия: формат проверяется здесь
        failed["errors"] = [f"elements: {error.error_count()} ошибок формата"]
        return failed, None, None
    stats = dict(result.get("stats", {}))
    if kind == "pdf":
        stats["text_layer_chars"] = pre.get("text_layer_chars", 0)
        stats["pages"] = stats.get("pages") or pre.get("pages", 0)
    stats["ocr_possible"] = kind in ("pdf", "png", "jpg")
    stats["elements"] = len(elements.elements)
    answer = {
        "status": "ok",
        "partial": result.get("status") == "partial_success",
        "kind": kind,
        "stats": stats,
        "errors": result.get("errors", []),
    }
    return answer, result["document"], elements
