"""Этап 8: операции правки на эталонном .pptx, сверка нетронутых слайдов, отказы.

Эталон собирается нашим builder-ом: титул, тезисы с заметками, таблица, диаграмма, картинка.
"""

import io
import zipfile
from typing import Any

import pytest
from mcp_service.decks.builder import BuiltSlide, build_presentation, describe
from mcp_service.decks.editing import (
    EditError,
    Editor,
    VerificationError,
    apply_plan,
    archive_slides,
    dry_run,
    slide_digest,
    structure,
)
from PIL import Image
from pptx import Presentation
from pptxgen_contracts.slides import EditPlan, SlideSpec
from pydantic import ValidationError


def png(color: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "PNG")
    return buffer.getvalue()


def reference() -> bytes:
    specs = [
        SlideSpec(title="Годовой отчёт", layout="title", bullets=[{"text": "Итоги 2025"}]),
        SlideSpec(title="Итоги", bullets=[{"text": "Выручка выросла на 12%"}], notes="старые"),
        SlideSpec(
            title="Регионы",
            layout="table",
            table={"columns": ["Регион", "Выручка"], "rows": [["Урал", "120"]]},
        ),
        SlideSpec(
            title="Динамика",
            layout="chart",
            chart={
                "kind": "column",
                "categories": ["2024", "2025"],
                "series": [{"name": "Выручка", "values": [4.3, 4.8]}],
            },
        ),
        SlideSpec(title="Склад", layout="image", image_query="склад"),
    ]
    images = {4: png((200, 0, 0))}
    slides = [BuiltSlide(s, images.get(i)) for i, s in enumerate(specs)]
    return build_presentation("Отчёт", slides).data


REF = reference()


def plan(*ops: dict[str, Any]) -> EditPlan:
    return EditPlan.model_validate({"operations": list(ops)})


def slide_xml(data: bytes) -> list[bytes]:
    """XML слайдов в порядке показа (по presentation.xml), как байты из архива."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return [archive.read(name) for _, name in archive_slides(data)]


def shape_name(data: bytes, number: int, kind: str) -> str:
    prs = Presentation(io.BytesIO(data))
    slide = prs.slides[number - 1]
    for shape in slide.shapes:
        if (kind == "table" and shape.has_table) or (kind == "chart" and shape.has_chart):
            return str(shape.name)
        if kind == "picture" and shape.shape_type == 13:
            return str(shape.name)
    raise AssertionError(kind)


# ---------------------------------------------------------------- каждая операция


def test_replace_text_keeps_other_slides_bitwise() -> None:
    result = apply_plan(
        REF, plan({"op": "replace_text", "slide": 2, "find": "12%", "replace": "15%"})
    )
    info = describe(result.data)
    assert info[1]["texts"][1] == "Выручка выросла на 15%"
    before, after = slide_xml(REF), slide_xml(result.data)
    assert [a == b for a, b in zip(before, after, strict=True)] == [True, False, True, True, True]


def test_add_slide_at_position() -> None:
    spec = {"title": "Новый", "bullets": [{"text": "Пункт"}]}
    result = apply_plan(REF, plan({"op": "add_slide", "after": 1, "spec": spec}))
    titles = [s["title"] for s in describe(result.data)]
    assert titles == ["Годовой отчёт", "Новый", "Итоги", "Регионы", "Динамика", "Склад"]
    before, after = slide_xml(REF), slide_xml(result.data)
    assert after[0] == before[0]
    assert after[2:] == before[1:]


def test_delete_and_move_slides() -> None:
    result = apply_plan(
        REF,
        plan({"op": "delete_slide", "slide": 3}, {"op": "move_slide", "slide": 4, "to": 1}),
    )
    titles = [s["title"] for s in describe(result.data)]
    assert titles == ["Склад", "Годовой отчёт", "Итоги", "Динамика"]
    before = dict(zip(["t", "i", "r", "d", "s"], slide_xml(REF), strict=True))
    assert slide_xml(result.data) == [before["s"], before["t"], before["i"], before["d"]]


def test_set_notes_changes_only_notes() -> None:
    result = apply_plan(REF, plan({"op": "set_notes", "slide": 2, "notes": "новые заметки"}))
    assert describe(result.data)[1]["notes"] == "новые заметки"
    assert slide_xml(result.data) == slide_xml(REF)  # заметки — отдельная часть файла


def test_duplicate_slide_with_chart_and_picture() -> None:
    result = apply_plan(
        REF, plan({"op": "duplicate_slide", "slide": 4}, {"op": "duplicate_slide", "slide": 6})
    )
    info = describe(result.data)
    assert [s["title"] for s in info] == [
        "Годовой отчёт",
        "Итоги",
        "Регионы",
        "Динамика",
        "Динамика",
        "Склад",
        "Склад",
    ]
    assert info[4]["charts"] == 1
    assert info[6]["pictures"] == 1
    Presentation(io.BytesIO(result.data))  # файл открывается после копирования связей


def test_replace_image() -> None:
    name = shape_name(REF, 5, "picture")
    result = apply_plan(
        REF,
        plan({"op": "replace_image", "slide": 5, "shape": name, "image_query": "офис"}),
        fetch_image=lambda query: png((0, 0, 200)),
    )
    prs = Presentation(io.BytesIO(result.data))
    picture = next(s for s in prs.slides[4].shapes if s.shape_type == 13)
    assert Image.open(io.BytesIO(picture.image.blob)).getpixel((1, 1)) == (0, 0, 200)


def test_update_table_resizes() -> None:
    name = shape_name(REF, 3, "table")
    table = {
        "columns": ["Регион", "2024", "2025"],
        "rows": [["Урал", "100", "120"], ["Сибирь", "80", "95"]],
    }
    result = apply_plan(
        REF, plan({"op": "update_table", "slide": 3, "shape": name, "table": table})
    )
    prs = Presentation(io.BytesIO(result.data))
    shape = next(s for s in prs.slides[2].shapes if s.has_table)
    cells = [[c.text for c in row.cells] for row in shape.table.rows]
    assert cells == [["Регион", "2024", "2025"], ["Урал", "100", "120"], ["Сибирь", "80", "95"]]


def test_update_chart_data_and_kind_guard() -> None:
    name = shape_name(REF, 4, "chart")
    chart = {
        "kind": "column",
        "categories": ["2023", "2024", "2025"],
        "series": [{"name": "Выручка", "values": [3.9, 4.3, 4.8]}],
    }
    result = apply_plan(
        REF, plan({"op": "update_chart", "slide": 4, "shape": name, "chart": chart})
    )
    prs = Presentation(io.BytesIO(result.data))
    plot = next(s for s in prs.slides[3].shapes if s.has_chart).chart.plots[0]
    assert list(plot.categories) == ["2023", "2024", "2025"]
    with pytest.raises(EditError, match="тип диаграммы"):
        apply_plan(
            REF,
            plan(
                {"op": "update_chart", "slide": 4, "shape": name, "chart": {**chart, "kind": "pie"}}
            ),
        )


# ---------------------------------------------------------------- отказы и сверка


def test_operations_outside_whitelist_rejected_by_schema() -> None:
    for bad in (
        {"op": "run_macro", "slide": 1},
        {"op": "replace_text", "slide": 0, "find": "x", "replace": "y"},
        {"op": "delete_slide", "slide": 1, "extra": True},
    ):
        with pytest.raises(ValidationError):
            plan(bad)


@pytest.mark.parametrize(
    ("op", "message"),
    [
        ({"op": "delete_slide", "slide": 9}, "слайд 9 из 5"),
        ({"op": "move_slide", "slide": 1, "to": 6}, "слайд 6 из 5"),
        (
            {"op": "replace_text", "slide": 2, "find": "нет такого", "replace": "x"},
            "не найден текст",
        ),
        (
            {
                "op": "update_table",
                "slide": 2,
                "shape": "Нет",
                "table": {"columns": ["a"], "rows": [["b"]]},
            },
            "нет фигуры",
        ),
    ],
)
def test_bad_indices_and_shapes_rejected(op: dict[str, Any], message: str) -> None:
    with pytest.raises(EditError, match=message):
        dry_run(REF, plan(op))


def test_index_check_follows_count_changes() -> None:
    ok = plan({"op": "delete_slide", "slide": 5}, {"op": "set_notes", "slide": 4, "notes": "x"})
    dry_run(REF, ok)
    with pytest.raises(EditError):
        dry_run(
            REF,
            plan({"op": "delete_slide", "slide": 1}, {"op": "set_notes", "slide": 5, "notes": "x"}),
        )


def test_original_is_not_changed() -> None:
    copy = bytes(REF)
    apply_plan(REF, plan({"op": "delete_slide", "slide": 1}))
    assert copy == REF


def test_verification_catches_change_of_untouched_slide() -> None:
    editor = Editor(REF)
    editor.apply(plan({"op": "set_notes", "slide": 2, "notes": "x"}))
    editor.slides[0].shapes.title.text = "Подмена"  # мимо операций
    with pytest.raises(VerificationError, match="не касались"):
        editor.result()


def test_structure_for_editor_agent() -> None:
    info = structure(REF)
    assert [s["slide"] for s in info] == [1, 2, 3, 4, 5]
    assert info[1]["notes"] == "старые"
    assert any("table" in shape for shape in info[2]["shapes"])
    assert any(shape.get("picture") for shape in info[4]["shapes"])
    assert all("id" in shape and "name" in shape for s in info for shape in s["shapes"])


def test_result_hashes_match_slides() -> None:
    result = apply_plan(REF, plan({"op": "set_notes", "slide": 1, "notes": "x"}))
    prs = Presentation(io.BytesIO(result.data))
    assert result.slide_hashes == [slide_digest(s) for s in prs.slides]
    assert result.slide_count == 5


def test_untouched_bytes_restored_even_when_archive_names_are_out_of_order() -> None:
    """PowerPoint не упорядочивает имена частей: слайд 1 может лежать в slide5.xml."""
    shuffled = apply_plan(REF, plan({"op": "move_slide", "slide": 5, "to": 1}))
    names = [name for _, name in archive_slides(shuffled.data)]
    assert names[0] != "ppt/slides/slide1.xml"
    result = apply_plan(shuffled.data, plan({"op": "set_notes", "slide": 1, "notes": "x"}))
    assert slide_xml(result.data) == slide_xml(shuffled.data)


# ---------------------------------------------------------------- основной текст, а не заголовок


def empty_body_deck() -> bytes:
    """Слайд «Заголовок и объект» с пустым плейсхолдером основного текста (как в чужих файлах)."""
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Итоги"
    buffer = io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue()


def test_structure_marks_roles_and_shows_empty_body() -> None:
    shapes = structure(empty_body_deck())[0]["shapes"]
    title = next(s for s in shapes if s.get("role") == "title")
    body = next(s for s in shapes if s.get("role") == "body")
    assert title["text"] == "Итоги"
    assert body["text"] == ""  # пустой плейсхолдер виден агенту
    roles = {s.get("role") for s in structure(REF)[1]["shapes"]}
    assert {"title", "body"} <= roles


def test_replace_text_without_find_fills_body_not_title() -> None:
    data = empty_body_deck()
    body = next(s for s in structure(data)[0]["shapes"] if s.get("role") == "body")
    result = apply_plan(
        data,
        plan(
            {
                "op": "replace_text",
                "slide": 1,
                "shape": body["name"],
                "find": "",
                "replace": "Выручка выросла\nРасходы снизились",
            }
        ),
    )
    shapes = structure(result.data)[0]["shapes"]
    assert next(s for s in shapes if s["role"] == "title")["text"] == "Итоги"
    assert next(s for s in shapes if s["role"] == "body")["text"] == (
        "Выручка выросла\nРасходы снизились"
    )
    prs = Presentation(io.BytesIO(result.data))
    paragraphs = [p.text for p in prs.slides[0].placeholders[1].text_frame.paragraphs]
    assert paragraphs == ["Выручка выросла", "Расходы снизились"]


def test_replace_whole_text_keeps_font_of_first_run() -> None:
    before = Presentation(io.BytesIO(REF)).slides[1]
    body = next(s for s in before.placeholders if s.placeholder_format.idx != 0)
    size = body.text_frame.paragraphs[0].runs[0].font.size
    result = apply_plan(
        REF,
        plan(
            {
                "op": "replace_text",
                "slide": 2,
                "shape": body.name,
                "find": "",
                "replace": "Новый\nтекст",
            }
        ),
    )
    after = Presentation(io.BytesIO(result.data)).slides[1]
    frame = next(s for s in after.placeholders if s.name == body.name).text_frame
    assert [p.text for p in frame.paragraphs] == ["Новый", "текст"]
    assert all(p.runs[0].font.size == size for p in frame.paragraphs)
    assert after.shapes.title.text == "Итоги"


def test_replace_whole_text_needs_text_shape() -> None:
    with pytest.raises(EditError, match="нет текста"):
        dry_run(
            REF,
            plan(
                {
                    "op": "replace_text",
                    "slide": 3,
                    "shape": shape_name(REF, 3, "table"),
                    "find": "",
                    "replace": "x",
                }
            ),
        )
