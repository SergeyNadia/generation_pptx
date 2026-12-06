"""Этап 9: каждая проверка ловит свой дефект на специально сломанных файлах; завершение задачи."""

import io
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.memory import FakeModelClient, MemoryFileStore, MemoryRepository
from app.core.checks import check_deck, external_problems, overflow_warnings, strip_external_links
from app.core.finish import Finisher, is_blank
from app.core.keys import version_key
from app.core.ports import ModelServiceError, NewVersion, RunContext
from app.core.pptx_builder import BuiltSlide, build_presentation
from app.core.schemas import SlideSpec
from PIL import Image
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

OWNER = "alice"


def good() -> bytes:
    specs = [
        SlideSpec(title="Отчёт", layout="title", bullets=[{"text": "2025"}]),
        SlideSpec(title="Итоги", bullets=[{"text": "Выручка выросла"}]),
    ]
    return build_presentation("x", [BuiltSlide(s) for s in specs]).data


def save(prs: Any) -> bytes:
    buffer = io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue()


def test_good_deck_passes() -> None:
    assert check_deck(good(), 2) == []
    assert overflow_warnings(good()) == []


def test_broken_file() -> None:
    assert check_deck(b"PK\x03\x04 not a deck", None)[0].startswith("файл не открывается")


def test_empty_slide() -> None:
    prs = Presentation(io.BytesIO(good()))
    prs.slides.add_slide(prs.slide_layouts[6])  # Blank
    assert check_deck(save(prs), None) == ["слайд 3 пустой"]


def test_unfilled_placeholder() -> None:
    prs = Presentation(io.BytesIO(good()))
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Заголовок есть, тело пустое"
    problems = check_deck(save(prs), None)
    assert len(problems) == 1
    assert "незаполненный плейсхолдер" in problems[0]


def test_slide_count_and_limit() -> None:
    assert check_deck(good(), 3) == ["слайдов 2, а в плане 3"]
    assert check_deck(good(), None, max_slides=1) == ["слайдов 2, допустимо не больше 1"]


def test_text_overflow_detected_and_builder_shrinks() -> None:
    prs = Presentation(io.BytesIO(good()))
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(0.6))
    box.text_frame.text = "Очень длинный текст, который не помещается в маленькую рамку. " * 6
    for run in box.text_frame.paragraphs[0].runs:
        run.font.size = Pt(24)
    assert overflow_warnings(save(prs)) == [f"слайд 3: текст может не влезать в «{box.name}»"]

    bullets = [{"text": "Длинный тезис о росте выручки в регионах и новых продуктах. " * 3}] * 6
    built = build_presentation("x", [BuiltSlide(SlideSpec(title="Плотный слайд", bullets=bullets))])
    deck = Presentation(io.BytesIO(built.data))
    body = [s for s in deck.slides[0].shapes if s.has_text_frame][1]
    assert body.text_frame.paragraphs[0].runs[0].font.size < Pt(20)  # кегль уменьшен с 20 pt
    assert overflow_warnings(built.data) == [] or built.warnings  # не влезло — есть замечание


def with_link(url: str) -> bytes:
    prs = Presentation(io.BytesIO(good()))
    run = prs.slides[1].shapes[1].text_frame.paragraphs[0].runs[0]
    run.hyperlink.address = url
    return save(prs)


def with_remote_picture(url: str) -> bytes:
    prs = Presentation(io.BytesIO(good()))
    slide = prs.slides[1]
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, "PNG")
    picture = slide.shapes.add_picture(buffer, Inches(1), Inches(1))
    rid = slide.part.relate_to(url, RT.IMAGE, is_external=True)
    picture._element.blipFill.find(qn("a:blip")).set(qn("r:link"), rid)
    return save(prs)


def test_external_link_outside_whitelist() -> None:
    allowed = frozenset({"rosstat.gov.ru"})
    assert check_deck(with_link("https://rosstat.gov.ru/stat"), 2, allowed_hosts=allowed) == []
    problems = check_deck(with_link("https://evil.example/x"), 2, allowed_hosts=allowed)
    assert len(problems) == 1
    assert "ссылка вне белого списка" in problems[0]


def test_remote_picture_is_rejected() -> None:
    problems = external_problems(with_remote_picture("https://cdn.example/a.png"), frozenset())
    assert len(problems) == 1
    assert "внешний ресурс" in problems[0]


def test_strip_external_links_for_uploaded_decks() -> None:
    allowed = frozenset({"rosstat.gov.ru"})
    clean, removed = strip_external_links(with_link("https://evil.example/x"), allowed)
    assert removed == 1
    assert check_deck(clean, 2, allowed_hosts=allowed) == []
    assert "Выручка выросла" in Presentation(io.BytesIO(clean)).slides[1].shapes[1].text_frame.text
    clean, removed = strip_external_links(with_remote_picture("https://cdn.example/a.png"), allowed)
    assert (removed, external_problems(clean, allowed)) == (1, [])
    kept = with_link("https://rosstat.gov.ru/a")
    assert strip_external_links(kept, allowed) == (kept, 0)  # без лишних связей — байт в байт


# ---------------------------------------------------------------- завершение: превью и замечания


def png(color: str, frame: bool = False) -> bytes:
    from PIL import ImageDraw

    image = Image.new("RGB", (40, 30), color)
    if frame:
        ImageDraw.Draw(image).rectangle((2, 2, 30, 20), outline="black")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def test_blank_png_detection() -> None:
    assert is_blank(png("white"))
    assert not is_blank(png("white", frame=True))


class Models(FakeModelClient):
    def __init__(self, files: MemoryFileStore, answer: Any = None) -> None:
        super().__init__(files)
        self.answer = answer

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "render_preview" and self.answer is not None:
            if isinstance(self.answer, Exception):
                raise self.answer
            return dict(self.answer(arguments))
        return super().call_tool(ctx, name, arguments)


def setup(
    answer: Any = None, data: bytes | None = None
) -> tuple[Finisher, RunContext, Any, MemoryFileStore]:
    repo, files = MemoryRepository(), MemoryFileStore()
    presentation = repo.create_presentation(OWNER, "x")
    version_id = uuid.uuid4()
    key = version_key(OWNER, presentation.id, version_id)
    files.put(key, data or good())
    version = repo.add_version(
        OWNER, presentation.id, NewVersion(file_key=key, id=version_id, slide_count=2)
    )
    ctx = RunContext(OWNER, uuid.uuid4(), uuid.uuid4(), Decimal("0.2"), step="finish")
    return Finisher(repo, files, Models(files, answer)), ctx, version, files


def test_finisher_renders_and_records_previews() -> None:
    finisher, ctx, version, _ = setup()
    report = finisher.finish(ctx, version.presentation_id, "generate")
    assert (report.preview_count, report.warnings) == (2, [])


def test_finisher_rejects_foreign_preview_keys() -> None:
    finisher, ctx, version, _ = setup(lambda args: {"keys": ["previews/bob/x/001.png"]})
    report = finisher.finish(ctx, version.presentation_id, "generate")
    assert report.preview_count == 0
    assert "ключи не совпадают" in report.warnings[0]


def test_finisher_reports_blank_and_missing_png() -> None:
    def answer(args: dict[str, Any]) -> dict[str, Any]:
        key = f"previews/{OWNER}/{args['key'].rsplit('/', 1)[-1][:-5]}/001.png"
        finisher.files.put(key, png("white"))
        return {"keys": [key]}

    finisher, ctx, version, _ = setup(answer)
    report = finisher.finish(ctx, version.presentation_id, "generate")
    assert report.warnings == ["превью: 1 PNG на 2 слайдов", "пустые PNG-превью слайдов: [1]"]


def test_render_failure_is_warning_not_error() -> None:
    finisher, ctx, version, _ = setup(ModelServiceError("tool_error", "LibreOffice: timeout", 502))
    report = finisher.finish(ctx, version.presentation_id, "generate")
    assert report.preview_count == 0
    assert report.warnings[0].startswith("превью не построено")


def test_scenario_3_slides_without_sources_are_reported() -> None:
    finisher, ctx, version, _ = setup()
    report = finisher.finish(ctx, version.presentation_id, "from_docs")
    assert report.warnings == ["слайды без привязки к чанкам документов: [2]"]


@pytest.mark.parametrize("scenario", ["generate", "edit"])
def test_sources_not_required_outside_scenario_3(scenario: str) -> None:
    finisher, ctx, version, _ = setup()
    assert finisher.finish(ctx, version.presentation_id, scenario).warnings == []
