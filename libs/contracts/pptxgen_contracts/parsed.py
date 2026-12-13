"""Элементы разобранного документа: mcp (Docling) → llm (Quality Gate и чанкование).

mcp пишет два объекта в SeaweedFS: полный DoclingDocument JSON (`parsed/<owner>/<doc>.json`)
и упрощённый список элементов (`parsed/<owner>/<doc>.elements.json`), а элементы возвращает
в ответе parse_document: у llm нет доступа к SeaweedFS, и ему не нужен Docling.

Элемент — один кандидат в чанк от Docling HierarchicalChunker: абзац, список (пункты
склеены), таблица (сетка ячеек и число строк шапки), код, формула, подпись. У каждого —
путь заголовков и страницы. Колонтитулы Docling кладёт в слой furniture и в элементы не
отдаёт; llm всё равно чистит их эвристикой (номера страниц, повторы на страницах).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ELEMENTS_FORMAT = "pptxgen.elements/1"
ElementType = Literal["text", "list", "table", "code", "formula", "caption", "other"]

MAX_ELEMENTS = 50_000
MAX_TEXT = 200_000
MAX_CELL = 5_000


class ParsedElement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ElementType
    text: str = Field(default="", max_length=MAX_TEXT)
    headings: list[str] = Field(default_factory=list, max_length=32)
    pages: list[int] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list, description="метки Docling (DocItemLabel)")
    rows: list[list[str]] = Field(default_factory=list, description="таблица: сетка ячеек")
    header_rows: int = Field(default=0, ge=0)
    caption: str = Field(default="", max_length=MAX_CELL)


class ParsedElements(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["pptxgen.elements/1"] = "pptxgen.elements/1"
    document_id: str
    elements: list[ParsedElement] = Field(default_factory=list, max_length=MAX_ELEMENTS)


def elements_key(owner_id: str, document_id: str) -> str:
    return f"parsed/{owner_id}/{document_id}.elements.json"
