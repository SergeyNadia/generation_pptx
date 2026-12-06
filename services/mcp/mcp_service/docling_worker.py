"""Отдельный процесс разбора документа Docling (запускает parsing.py с таймаутом).

Самостоятельный скрипт: только stdlib и docling, без пакета mcp_service — так его можно
запустить любым интерпретатором, где установлен Docling. Процесс без сети и секретов:
модели берутся из каталога artifacts (скачаны при сборке образа), HF_HUB_OFFLINE=1.

    python docling_worker.py <вход> <выход.json> <pdf|docx|pptx|html|png|jpg> [artifacts]
"""

import json
import sys
from io import BytesIO
from pathlib import Path
from typing import Any

FORMATS = {"pdf", "docx", "pptx", "html", "png", "jpg"}
OCR_LANGS = ["rus", "eng"]


def build_converter(kind: str, artifacts: str | None) -> Any:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
    from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption

    options = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        ocr_options=TesseractCliOcrOptions(lang=OCR_LANGS),
    )
    if artifacts:
        options.artifacts_path = artifacts
    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=options),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=options),
        }
    )


def stats_of(document: Any) -> dict[str, Any]:
    texts = [getattr(item, "text", "") or "" for item in getattr(document, "texts", [])]
    joined = " ".join(texts)
    letters = [ch for ch in joined if ch.isalpha()]
    cyrillic = sum("а" <= ch.lower() <= "я" or ch in "ёЁ" for ch in letters)
    return {
        "pages": len(getattr(document, "pages", {}) or {}),
        "text_items": len(texts),
        "text_chars": len(joined.strip()),
        "tables": len(getattr(document, "tables", []) or []),
        "pictures": len(getattr(document, "pictures", []) or []),
        "cyrillic_ratio": round(cyrillic / len(letters), 3) if letters else 0.0,
    }


TYPE_BY_LABEL = {
    "table": "table",
    "list_item": "list",
    "code": "code",
    "formula": "formula",
    "caption": "caption",
    "text": "text",
    "paragraph": "text",
    "footnote": "text",
    "reference": "text",
}
FURNITURE = {"page_header", "page_footer"}


def elements_of(document: Any) -> list[dict[str, Any]]:
    """Кандидаты в чанки (раздел 5.2, шаг 2): HierarchicalChunker — элемент и путь заголовков.

    Таблица отдаётся сеткой ячеек: шапку в каждый кусок таблицы добавит backend.
    """
    from docling_core.transforms.chunker import HierarchicalChunker
    from docling_core.types.doc import TableItem

    elements: list[dict[str, Any]] = []
    for chunk in HierarchicalChunker(merge_list_items=True).chunk(document):
        items = list(chunk.meta.doc_items or [])
        labels = sorted({str(getattr(item.label, "value", item.label)) for item in items})
        if labels and set(labels) <= FURNITURE:
            continue
        pages = sorted({p.page_no for item in items for p in (item.prov or [])})
        headings = [str(h) for h in (chunk.meta.headings or [])]
        table = next((item for item in items if isinstance(item, TableItem)), None)
        if table is not None:
            grid = [[str(cell.text or "") for cell in row] for row in table.data.grid]
            header_rows = 0
            for row in table.data.grid:
                if row and any(cell.column_header for cell in row):
                    header_rows += 1
                else:
                    break
            elements.append(
                {
                    "type": "table",
                    "headings": headings,
                    "pages": pages,
                    "labels": labels,
                    "rows": grid,
                    "header_rows": header_rows,
                    "caption": str(table.caption_text(document) or ""),
                }
            )
            continue
        kinds = {TYPE_BY_LABEL.get(label, "other") for label in labels}
        kind = kinds.pop() if len(kinds) == 1 else "text"
        elements.append(
            {
                "type": kind,
                "text": chunk.text,
                "headings": headings,
                "pages": pages,
                "labels": labels,
            }
        )
    return elements


def main(argv: list[str]) -> int:
    source, target, kind = Path(argv[1]), Path(argv[2]), argv[3]
    artifacts = argv[4] if len(argv) > 4 and argv[4] else None
    if kind not in FORMATS:
        target.write_text(json.dumps({"status": "failure", "errors": [f"формат {kind}"]}))
        return 0
    try:
        from docling.datamodel.base_models import DocumentStream

        converter = build_converter(kind, artifacts)
        stream = DocumentStream(name=f"document.{kind}", stream=BytesIO(source.read_bytes()))
        result = converter.convert(stream, raises_on_error=False)
    except Exception as error:  # нет моделей, битый файл и т. п. — ответ, а не падение
        message = f"{type(error).__name__}: {str(error)[:300]}"
        target.write_text(
            json.dumps({"status": "failure", "errors": [message]}, ensure_ascii=False)
        )
        return 0
    status = str(getattr(result.status, "value", result.status)).lower()
    payload: dict[str, Any] = {
        "status": status,
        "errors": [str(getattr(e, "error_message", e))[:300] for e in result.errors or []],
    }
    if result.document is not None and status != "failure":
        payload["document"] = result.document.export_to_dict()
        payload["stats"] = stats_of(result.document)
        try:
            payload["elements"] = elements_of(result.document)
        except Exception as error:  # без элементов документ не чанкуется — это отказ
            payload["status"] = "failure"
            payload["errors"].append(f"elements: {type(error).__name__}: {str(error)[:200]}")
    target.write_text(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
