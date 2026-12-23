"""Pydantic-схемы ответов моделей (раздел 3.3): llm проверяет ответы моделей по ним, mcp
собирает и правит .pptx по тем же схемам (build_pptx, edit_pptx).

- Plan — план презентации от роли orchestrator (до 20 слайдов).
- SlideSpec — один слайд от роли slide-writer: текст, таблица, диаграмма, image_query.
- EditPlan — операции Editor-агента из белого списка (9 типов, раздел 5.3).

Модели строгие (extra="forbid"); JSON Schema для провайдера берётся из response_json_schema.
"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_SLIDES = 20

Text120 = Annotated[str, Field(min_length=1, max_length=120)]
Text300 = Annotated[str, Field(min_length=1, max_length=300)]
SlideNo = Annotated[int, Field(ge=1, le=200, description="Номер слайда, с 1")]
ShapeRef = Annotated[str, Field(min_length=1, max_length=120, description="Имя или id фигуры")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- SlideSpec


class Bullet(Strict):
    text: Text300
    level: int = Field(default=0, ge=0, le=2)


class TableSpec(Strict):
    columns: list[Annotated[str, Field(max_length=60)]] = Field(min_length=1, max_length=8)
    rows: list[list[Annotated[str, Field(max_length=120)]]] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def rows_match_columns(self) -> Self:
        width = len(self.columns)
        for number, row in enumerate(self.rows, start=1):
            if len(row) != width:
                raise ValueError(f"строка {number}: {len(row)} ячеек, а столбцов {width}")
        return self


class ChartSeries(Strict):
    name: Annotated[str, Field(min_length=1, max_length=60)]
    values: list[float] = Field(min_length=1, max_length=24)


class ChartSpec(Strict):
    kind: Literal["column", "bar", "line", "pie"]
    categories: list[Annotated[str, Field(max_length=60)]] = Field(min_length=1, max_length=24)
    series: list[ChartSeries] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def series_match_categories(self) -> Self:
        for item in self.series:
            if len(item.values) != len(self.categories):
                raise ValueError(
                    f"ряд {item.name!r}: {len(item.values)} значений, "
                    f"а категорий {len(self.categories)}"
                )
        if self.kind == "pie" and len(self.series) != 1:
            raise ValueError("для круговой диаграммы нужен ровно один ряд")
        return self


SlideLayout = Literal["title", "title_content", "two_content", "section", "table", "chart", "image"]


def _require_bullets(schema: dict[str, Any]) -> None:
    """bullets — обязательное поле схемы для модели (пустой список допустим у title и section)."""
    required = schema.setdefault("required", [])
    if "bullets" not in required:
        required.append("bullets")


class SlideSpec(Strict):
    """JSON одного слайда, который возвращает slide-writer."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_require_bullets)

    title: Text120
    layout: SlideLayout = "title_content"
    bullets: list[Bullet] = Field(default_factory=list, max_length=8)
    table: TableSpec | None = None
    chart: ChartSpec | None = None
    image_query: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    notes: str = Field(default="", max_length=2000)
    animation: Literal["none", "appear", "fade"] = "none"
    sources: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=20, description="id чанков, на которых основан слайд"
    )

    @model_validator(mode="after")
    def layout_has_content(self) -> Self:
        if self.layout == "table" and self.table is None:
            raise ValueError("макет table требует поле table")
        if self.layout == "chart" and self.chart is None:
            raise ValueError("макет chart требует поле chart")
        if self.layout == "image" and self.image_query is None:
            raise ValueError("макет image требует поле image_query")
        return self


# ---------------------------------------------------------------- Plan


class PlanSlide(Strict):
    title: Text120
    points: list[Text300] = Field(default_factory=list, max_length=6)
    layout: SlideLayout = "title_content"


class Plan(Strict):
    """План презентации от orchestrator: до 20 слайдов (лимит ТЗ)."""

    title: Text120
    language: Literal["ru", "en"] = "ru"
    slides: list[PlanSlide] = Field(min_length=1, max_length=MAX_SLIDES)

    def check_max_slides(self, limit: int) -> None:
        if len(self.slides) > limit:
            raise ValueError(f"в плане {len(self.slides)} слайдов, допустимо не больше {limit}")


# ---------------------------------------------------------------- операции редактирования


class ReplaceText(Strict):
    """Замена фрагмента `find` или — при пустом `find` — всего текста фигуры `shape`.

    Пустой `find` заполняет и пустой плейсхолдер (основной текст, подзаголовок);
    абзацы в `replace` разделяются переводом строки.
    """

    op: Literal["replace_text"]
    slide: SlideNo
    find: str = Field(
        max_length=500, description='Фрагмент для замены; "" — заменить весь текст фигуры shape'
    )
    replace: Annotated[str, Field(max_length=2000)]
    shape: ShapeRef | None = None

    @model_validator(mode="after")
    def whole_text_needs_shape(self) -> Self:
        if not self.find and self.shape is None:
            raise ValueError('replace_text с find "": укажите shape — чей текст заменить целиком')
        return self


class AddSlide(Strict):
    op: Literal["add_slide"]
    after: int = Field(ge=0, le=200, description="0 — в начало")
    spec: SlideSpec


class DeleteSlide(Strict):
    op: Literal["delete_slide"]
    slide: SlideNo


class MoveSlide(Strict):
    op: Literal["move_slide"]
    slide: SlideNo
    to: SlideNo


class SetNotes(Strict):
    op: Literal["set_notes"]
    slide: SlideNo
    notes: str = Field(max_length=2000)


class DuplicateSlide(Strict):
    op: Literal["duplicate_slide"]
    slide: SlideNo


class ReplaceImage(Strict):
    op: Literal["replace_image"]
    slide: SlideNo
    shape: ShapeRef
    image_query: Annotated[str, Field(min_length=1, max_length=100)]


class UpdateTable(Strict):
    op: Literal["update_table"]
    slide: SlideNo
    shape: ShapeRef
    table: TableSpec


class UpdateChart(Strict):
    op: Literal["update_chart"]
    slide: SlideNo
    shape: ShapeRef
    chart: ChartSpec


EditOperation = Annotated[
    ReplaceText
    | AddSlide
    | DeleteSlide
    | MoveSlide
    | SetNotes
    | DuplicateSlide
    | ReplaceImage
    | UpdateTable
    | UpdateChart,
    Field(discriminator="op"),
]

EDIT_OPERATION_TYPES = (
    "replace_text",
    "add_slide",
    "delete_slide",
    "move_slide",
    "set_notes",
    "duplicate_slide",
    "replace_image",
    "update_table",
    "update_chart",
)


class EditPlan(Strict):
    operations: list[EditOperation] = Field(min_length=1, max_length=50)

    def index_problems(self, slide_count: int) -> list[str]:
        """Индексы вне диапазона с учётом изменения числа слайдов по ходу операций."""
        problems: list[str] = []
        count = slide_count
        for number, op in enumerate(self.operations, start=1):
            slides = [getattr(op, "slide", None)]
            if isinstance(op, MoveSlide):
                slides.append(op.to)
            for index in slides:
                if index is not None and index > count:
                    problems.append(f"операция {number} ({op.op}): слайд {index} из {count}")
            if isinstance(op, AddSlide):
                if op.after > count:
                    problems.append(f"операция {number} (add_slide): after={op.after} из {count}")
                count += 1
            elif isinstance(op, DuplicateSlide):
                count += 1
            elif isinstance(op, DeleteSlide):
                count -= 1
        return problems


def response_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema для structured output провайдера (раздел 3.3)."""
    return model.model_json_schema()
