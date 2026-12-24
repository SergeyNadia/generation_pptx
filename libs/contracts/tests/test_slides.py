"""Этап 2: Pydantic-схемы Plan, SlideSpec и операций редактирования (раздел 5.3)."""

import json
from typing import Any

import pytest
from pptxgen_contracts.slides import (
    EDIT_OPERATION_TYPES,
    EditPlan,
    Plan,
    SlideSpec,
    response_json_schema,
)
from pydantic import TypeAdapter, ValidationError

VALID_SLIDE: dict[str, Any] = {
    "title": "Рынок 2026",
    "layout": "title_content",
    "bullets": [{"text": "Рост 12%", "level": 0}, {"text": "Драйвер — экспорт", "level": 1}],
    "notes": "Подчеркнуть экспорт",
    "sources": ["c12", "c07"],
}


def test_valid_slide_spec() -> None:
    spec = SlideSpec.model_validate(VALID_SLIDE)
    assert spec.bullets[1].level == 1
    assert spec.animation == "none"


@pytest.mark.parametrize(
    "patch",
    [
        {"title": ""},
        {"title": "x" * 121},
        {"bullets": [{"text": "a", "level": 3}]},
        {"bullets": [{"text": f"b{i}"} for i in range(9)]},
        {"unexpected": 1},
        {"layout": "table"},  # таблица заявлена, но не передана
        {"layout": "chart"},
        {"animation": "spin"},
        {"sources": ["c1"] * 21},
        {"image_query": "x" * 101},
    ],
)
def test_invalid_slide_spec(patch: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SlideSpec.model_validate({**VALID_SLIDE, **patch})


def test_table_and_chart_shapes() -> None:
    SlideSpec.model_validate(
        {
            "title": "Таблица",
            "layout": "table",
            "table": {"columns": ["Год", "Выручка"], "rows": [["2025", "10"], ["2026", "12"]]},
        }
    )
    with pytest.raises(ValidationError, match="столбц"):
        SlideSpec.model_validate(
            {"title": "T", "layout": "table", "table": {"columns": ["A", "B"], "rows": [["1"]]}}
        )
    SlideSpec.model_validate(
        {
            "title": "Диаграмма",
            "layout": "chart",
            "chart": {
                "kind": "column",
                "categories": ["Q1", "Q2"],
                "series": [{"name": "2026", "values": [1, 2]}],
            },
        }
    )
    with pytest.raises(ValidationError, match="значений"):
        SlideSpec.model_validate(
            {
                "title": "D",
                "layout": "chart",
                "chart": {
                    "kind": "line",
                    "categories": ["Q1", "Q2"],
                    "series": [{"name": "s", "values": [1]}],
                },
            }
        )
    with pytest.raises(ValidationError, match="один ряд"):
        SlideSpec.model_validate(
            {
                "title": "Pie",
                "layout": "chart",
                "chart": {
                    "kind": "pie",
                    "categories": ["a", "b"],
                    "series": [{"name": "1", "values": [1, 2]}, {"name": "2", "values": [3, 4]}],
                },
            }
        )


def test_plan_limits() -> None:
    plan = Plan.model_validate(
        {"title": "Доклад", "slides": [{"title": f"Слайд {i}"} for i in range(20)]}
    )
    assert len(plan.slides) == 20
    with pytest.raises(ValidationError):
        Plan.model_validate({"title": "Доклад", "slides": [{"title": "s"}] * 21})
    with pytest.raises(ValidationError):
        Plan.model_validate({"title": "Доклад", "slides": []})


def test_plan_max_slides_can_be_tightened() -> None:
    plan = Plan.model_validate({"title": "T", "slides": [{"title": "a"}, {"title": "b"}]})
    plan.check_max_slides(2)
    with pytest.raises(ValueError, match="слайдов"):
        plan.check_max_slides(1)


def test_edit_operations_whitelist_has_nine_types() -> None:
    assert set(EDIT_OPERATION_TYPES) == {
        "replace_text",
        "add_slide",
        "delete_slide",
        "move_slide",
        "set_notes",
        "duplicate_slide",
        "replace_image",
        "update_table",
        "update_chart",
    }


def test_edit_plan_discriminated_union() -> None:
    plan = EditPlan.model_validate(
        {
            "operations": [
                {"op": "replace_text", "slide": 3, "find": "Старый", "replace": "Новый"},
                {"op": "move_slide", "slide": 1, "to": 4},
                {"op": "add_slide", "after": 0, "spec": VALID_SLIDE},
                {"op": "set_notes", "slide": 2, "notes": "текст"},
            ]
        }
    )
    assert [type(op).__name__ for op in plan.operations] == [
        "ReplaceText",
        "MoveSlide",
        "AddSlide",
        "SetNotes",
    ]


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "run_macro", "slide": 1},
        {"op": "delete_slide", "slide": 0},
        {"op": "delete_slide", "slide": -1},
        {"op": "replace_text", "slide": 1, "find": "", "replace": "x"},
        {"op": "delete_slide", "slide": 1, "extra": True},
        {"op": "move_slide", "slide": 1},
    ],
)
def test_invalid_operations_rejected(operation: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EditPlan.model_validate({"operations": [operation]})


def test_operation_indexes_checked_against_deck() -> None:
    plan = EditPlan.model_validate(
        {
            "operations": [
                {"op": "delete_slide", "slide": 5},
                {"op": "move_slide", "slide": 1, "to": 9},
            ]
        }
    )
    problems = plan.index_problems(slide_count=4)
    assert len(problems) == 2
    # после удаления слайдов на один меньше: для move to=9 нужно 10 слайдов на входе
    assert len(plan.index_problems(slide_count=9)) == 1
    assert plan.index_problems(slide_count=10) == []


@pytest.mark.parametrize("model", [Plan, SlideSpec, EditPlan])
def test_response_json_schema_is_strict(model: Any) -> None:
    schema = response_json_schema(model)
    text = json.dumps(schema, ensure_ascii=False)
    assert '"additionalProperties": false' in text
    TypeAdapter(dict[str, Any]).validate_python(schema)


def test_replace_text_empty_find_needs_shape() -> None:
    whole = EditPlan.model_validate(
        {
            "operations": [
                {"op": "replace_text", "slide": 1, "shape": "Body 2", "find": "", "replace": "a"}
            ]
        }
    )
    assert whole.operations[0].find == ""
    with pytest.raises(ValidationError, match="укажите shape"):
        EditPlan.model_validate(
            {"operations": [{"op": "replace_text", "slide": 1, "find": "", "replace": "a"}]}
        )
    with pytest.raises(ValidationError):  # find обязателен: модель не может его пропустить
        EditPlan.model_validate(
            {"operations": [{"op": "replace_text", "slide": 1, "replace": "a"}]}
        )
