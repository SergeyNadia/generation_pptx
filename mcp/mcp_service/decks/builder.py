"""Сборка .pptx из плана и SlideSpec (раздел 5.3, шаг 3) на python-pptx.

Шаблон задаёт макеты и плейсхолдеры: по умолчанию встроенный шаблон python-pptx (4:3),
свой — через PPTX_TEMPLATE. Текст — в плейсхолдеры, таблицы и диаграммы — нативные объекты
PowerPoint, картинки — только из своего хранилища (байты передаёт вызывающий). Плейсхолдер,
которому нечего показать, удаляется: в файле не остаётся «Click to add text».

Анимации: готового API в python-pptx нет, поэтому `<p:timing>` вставляется по шаблону —
эффект входа «появление» (presetID 1) или «выцветание» (presetID 10) по щелчку для каждого
объекта содержимого слайда по порядку. [Проверено] файл открывается LibreOffice (рендер).
"""

import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.util import Emu, Pt
from pptxgen_contracts.slides import Bullet, SlideSpec

from mcp_service.decks import textfit

LAYOUT_NAMES = {
    "title": ("Title Slide", 0),
    "section": ("Section Header", 2),
    "title_content": ("Title and Content", 1),
    "two_content": ("Two Content", 3),
    "title_only": ("Title Only", 5),
}
CHART_TYPES = {
    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "bar": XL_CHART_TYPE.BAR_CLUSTERED,
    "line": XL_CHART_TYPE.LINE_MARKERS,
    "pie": XL_CHART_TYPE.PIE,
}
PRESET = {"appear": ("1", None), "fade": ("10", "fade")}
TABLE_ROW_MAX = Emu(640_080)  # 0,7" — строка таблицы, если места хватает
TEXT_SHARE = 0.5  # доля ширины под текст рядом с картинкой, таблицей или диаграммой
MARK_INDENT = 228_600  # отступ маркера в надписи, EMU (0,25")
_AFTER_BULLET = {qn("a:tabLst"), qn("a:defRPr"), qn("a:extLst")}
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"


@dataclass(frozen=True)
class BuiltSlide:
    spec: SlideSpec
    image: bytes | None = None


@dataclass
class BuildResult:
    data: bytes
    slide_count: int
    warnings: list[str] = field(default_factory=list)


def build_presentation(
    title: str, slides: Sequence[BuiltSlide], template: Path | None = None
) -> BuildResult:
    prs = Presentation(str(template)) if template else Presentation()
    warnings: list[str] = []
    for number, item in enumerate(slides, start=1):
        add_spec_slide(prs, item, number, warnings)
    prs.core_properties.title = title[:255]
    buffer = io.BytesIO()
    prs.save(buffer)
    return BuildResult(buffer.getvalue(), len(prs.slides), warnings)


# ---------------------------------------------------------------- слайд


def _layout(prs: Any, key: str) -> Any:
    name, index = LAYOUT_NAMES[key]
    for layout in prs.slide_layouts:
        if layout.name == name:
            return layout
    return prs.slide_layouts[index]


def add_spec_slide(prs: Any, item: BuiltSlide, number: int, warnings: list[str]) -> None:
    """Добавить в конец презентации слайд по SlideSpec (сборка и операция add_slide)."""
    spec = item.spec
    visual = spec.table is not None or spec.chart is not None or item.image is not None
    if spec.image_query and item.image is None:
        warnings.append(f"слайд {number}: картинка не найдена")
    subtitle_only = len(spec.bullets) <= 1 and not visual  # у title и section — один подзаголовок
    if spec.layout == "title" and subtitle_only:
        key = "title"
    elif spec.layout == "section" and subtitle_only:
        key = "section"
    elif visual:
        key = "title_only"
    elif spec.layout == "two_content" and len(spec.bullets) >= 2:
        key = "two_content"
    else:
        key = "title_content"
    slide = prs.slides.add_slide(_layout(prs, key))
    if slide.shapes.title is not None:
        slide.shapes.title.text = spec.title
    animated: list[Any] = []
    bodies = [
        ph
        for ph in slide.placeholders
        if ph.placeholder_format.type not in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE)
    ]
    left, top, width, height = _content_box(prs, slide)

    if key in ("title_content", "section", "title"):
        if bodies and spec.bullets:
            _fill(bodies[0].text_frame, spec.bullets)
            animated.append(bodies[0])
    elif key == "two_content":
        half = (len(spec.bullets) + 1) // 2
        parts = (spec.bullets[:half], spec.bullets[half:])
        for placeholder, part in zip(bodies[:2], parts, strict=False):
            if part:
                _fill(placeholder.text_frame, part)
                animated.append(placeholder)
    else:  # title_only: свои фигуры в области содержимого
        if spec.bullets:
            text_width = int(width * TEXT_SHARE)
            box = slide.shapes.add_textbox(left, top, text_width, height)
            box.text_frame.word_wrap = True
            _fill(box.text_frame, spec.bullets)
            _bullet_marks(box.text_frame)
            animated.append(box)
            left, width = left + text_width + Emu(150_000), width - text_width - Emu(150_000)
        shape = _visual(slide, spec, item.image, (left, top, width, height), warnings, number)
        if shape is not None:
            animated.append(shape)

    _remove_empty_placeholders(slide)
    for shape in slide.shapes:
        if shape.has_text_frame and not textfit.fit(shape):
            warnings.append(f"слайд {number}: текст не влезает в «{shape.name}» даже при 12 pt")
    if spec.notes:
        slide.notes_slide.notes_text_frame.text = spec.notes
    if spec.animation != "none" and animated:
        add_entrance_animation(slide, [s.shape_id for s in animated], spec.animation)


def _content_box(prs: Any, slide: Any) -> tuple[int, int, int, int]:
    margin = Emu(457_200)
    title = slide.shapes.title
    top = (title.top + title.height + Emu(100_000)) if title is not None else margin
    width = prs.slide_width - 2 * margin
    height = prs.slide_height - top - margin
    return margin, top, width, height


def _fill(frame: Any, bullets: Sequence[Bullet]) -> None:
    size = Pt(24 if len(bullets) <= 4 else 20 if len(bullets) <= 6 else 16)
    frame.clear()
    for index, bullet in enumerate(bullets):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = bullet.text
        paragraph.level = bullet.level
        for run in paragraph.runs:
            run.font.size = Pt(max(size.pt - 2 * bullet.level, 12))


def _bullet_marks(frame: Any) -> None:
    """Маркеры «•» в надписи: у textbox их нет, а у плейсхолдера содержимого они из макета."""
    for paragraph in frame.paragraphs:
        ppr = paragraph._p.get_or_add_pPr()
        level = paragraph.level
        ppr.set("marL", str(MARK_INDENT * (level + 1)))
        ppr.set("indent", str(-MARK_INDENT))
        for tag in ("a:buNone", "a:buAutoNum", "a:buChar"):
            for old in ppr.findall(qn(tag)):
                ppr.remove(old)
        mark = ppr.makeelement(qn("a:buChar"), {"char": "•" if level == 0 else "–"})
        after = next((c for c in ppr if c.tag in _AFTER_BULLET), None)  # порядок схемы a:pPr
        if after is None:
            ppr.append(mark)
        else:
            after.addprevious(mark)


def _visual(
    slide: Any,
    spec: SlideSpec,
    image: bytes | None,
    box: tuple[int, int, int, int],
    warnings: list[str],
    number: int,
) -> Any:
    left, top, width, height = box
    if spec.table is not None:
        table = spec.table
        rows, cols = len(table.rows) + 1, len(table.columns)
        row_height = min(TABLE_ROW_MAX, height // rows)  # малую таблицу не сжимаем в полоску
        frame = slide.shapes.add_table(rows, cols, left, top, width, row_height * rows)
        size = Pt(16 if rows <= 4 and cols <= 2 else 14 if rows <= 8 else 11)  # столбец ~4 см
        for c, name in enumerate(table.columns):
            _cell(frame.table.cell(0, c), name, size)
        for r, row in enumerate(table.rows, start=1):
            for c, value in enumerate(row):
                _cell(frame.table.cell(r, c), value, size)
        return frame
    if spec.chart is not None:
        data = CategoryChartData()  # type: ignore[no-untyped-call]
        data.categories = list(spec.chart.categories)
        for series in spec.chart.series:
            data.add_series(series.name, list(series.values))  # type: ignore[no-untyped-call]
        kind = CHART_TYPES[spec.chart.kind]
        frame = slide.shapes.add_chart(kind, left, top, width, height, data)
        chart = frame.chart
        chart.has_legend = spec.chart.kind == "pie" or len(spec.chart.series) > 1
        if chart.has_legend:
            chart.legend.position = XL_LEGEND_POSITION.BOTTOM
            chart.legend.include_in_layout = False
        return frame
    if image is not None:
        try:
            picture = slide.shapes.add_picture(io.BytesIO(image), left, top)
        except Exception as error:  # битая картинка не валит сборку: слайд без неё
            warnings.append(f"слайд {number}: картинка не вставлена ({type(error).__name__})")
            return None
        scale = min(width / picture.width, height / picture.height, 1.0)
        picture.width, picture.height = int(picture.width * scale), int(picture.height * scale)
        picture.left = left + (width - picture.width) // 2
        picture.top = top + (height - picture.height) // 2
        return picture
    return None


def _cell(cell: Any, text: str, size: Pt) -> None:
    cell.text = text
    for paragraph in cell.text_frame.paragraphs:
        for run in paragraph.runs:
            run.font.size = size


def _remove_empty_placeholders(slide: Any) -> None:
    for placeholder in list(slide.placeholders):
        frame = placeholder.text_frame if placeholder.has_text_frame else None
        if frame is None or not frame.text.strip():
            element = placeholder._element
            element.getparent().remove(element)


# ---------------------------------------------------------------- анимация


def add_entrance_animation(slide: Any, shape_ids: Sequence[int], effect: str) -> None:
    """Эффект входа по щелчку для каждой фигуры по порядку (шаблон XML PowerPoint)."""
    preset, fade = PRESET[effect]
    counter = iter(range(3, 10_000))
    clicks = []
    for spid in shape_ids:
        par_id, inner_id, effect_id, set_id = (next(counter) for _ in range(4))
        behaviours = (
            f'<p:set><p:cBhvr><p:cTn id="{set_id}" dur="1" fill="hold"><p:stCondLst>'
            f'<p:cond delay="0"/></p:stCondLst></p:cTn><p:tgtEl><p:spTgt spid="{spid}"/>'
            "</p:tgtEl><p:attrNameLst><p:attrName>style.visibility</p:attrName>"
            '</p:attrNameLst></p:cBhvr><p:to><p:strVal val="visible"/></p:to></p:set>'
        )
        if fade:
            fade_id = next(counter)
            behaviours += (
                f'<p:animEffect transition="in" filter="{fade}"><p:cBhvr>'
                f'<p:cTn id="{fade_id}" dur="500"/><p:tgtEl><p:spTgt spid="{spid}"/></p:tgtEl>'
                "</p:cBhvr></p:animEffect>"
            )
        clicks.append(
            f'<p:par><p:cTn id="{par_id}" fill="hold"><p:stCondLst><p:cond delay="indefinite"/>'
            f'</p:stCondLst><p:childTnLst><p:par><p:cTn id="{inner_id}" fill="hold">'
            '<p:stCondLst><p:cond delay="0"/></p:stCondLst><p:childTnLst><p:par>'
            f'<p:cTn id="{effect_id}" presetID="{preset}" presetClass="entr" presetSubtype="0" '
            'fill="hold" nodeType="clickEffect"><p:stCondLst><p:cond delay="0"/></p:stCondLst>'
            f"<p:childTnLst>{behaviours}</p:childTnLst></p:cTn></p:par></p:childTnLst></p:cTn>"
            "</p:par></p:childTnLst></p:cTn></p:par>"
        )
    xml = (
        f'<p:timing xmlns:p="{P_NS}"><p:tnLst><p:par>'
        '<p:cTn id="1" dur="indefinite" restart="never" nodeType="tmRoot"><p:childTnLst>'
        '<p:seq concurrent="1" nextAc="seek"><p:cTn id="2" dur="indefinite" nodeType="mainSeq">'
        f"<p:childTnLst>{''.join(clicks)}</p:childTnLst></p:cTn>"
        '<p:prevCondLst><p:cond evt="onPrev" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond>'
        '</p:prevCondLst><p:nextCondLst><p:cond evt="onNext" delay="0"><p:tgtEl><p:sldTgt/>'
        "</p:tgtEl></p:cond></p:nextCondLst></p:seq></p:childTnLst></p:cTn></p:par></p:tnLst>"
        "</p:timing>"
    )
    timing = parse_xml(xml)
    root = slide._element
    for old in root.findall(qn("p:timing")):
        root.remove(old)
    # порядок дочерних элементов p:sld: cSld, clrMapOvr, transition, timing, extLst
    anchor = root.find(qn("p:transition"))
    if anchor is None:
        anchor = root.find(qn("p:clrMapOvr"))
    if anchor is None:
        anchor = root.find(qn("p:cSld"))
    anchor.addnext(timing)


# ---------------------------------------------------------------- разбор готового файла


def describe(data: bytes) -> list[dict[str, Any]]:
    """Краткое описание слайдов (для тестов и проверок этапа 9)."""
    prs = Presentation(io.BytesIO(data))
    result = []
    for slide in prs.slides:
        texts = [s.text_frame.text for s in slide.shapes if s.has_text_frame]
        result.append(
            {
                "layout": slide.slide_layout.name,
                "title": slide.shapes.title.text if slide.shapes.title is not None else "",
                "texts": texts,
                "placeholders": [p.placeholder_format.type for p in slide.placeholders],
                "tables": sum(1 for s in slide.shapes if s.has_table),
                "charts": sum(1 for s in slide.shapes if s.has_chart),
                "pictures": sum(1 for s in slide.shapes if s.shape_type == 13),
                "notes": slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else "",
                "animated": slide._element.find(qn("p:timing")) is not None,
            }
        )
    return result


ImageLoader = Callable[[str], bytes]
