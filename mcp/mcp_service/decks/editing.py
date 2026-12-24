"""Применение операций Editor-агента к копии .pptx и сверка (раздел 5.3, «Редактирование»).

Белый список: replace_text, add_slide, delete_slide, move_slide, set_notes [ТЗ],
duplicate_slide, replace_image, update_table, update_chart [Студент]. Всё остальное
отклоняет Pydantic (дискриминатор `op`), индексы и фигуры проверяются при применении.

Сверка: у каждого исходного слайда — стабильный id (`p:sldId/@id`) и хэш его XML.
Слайды, которых не касалась ни одна операция, после правки должны иметь тот же хэш, а число
слайдов — сойтись с ожидаемым. Затем в итоговый архив возвращаются исходные байты XML
нетронутых слайдов: они побитово совпадают с исходным файлом (python-pptx при сохранении
переписывает XML всех частей, хотя смысл не меняется).
"""

import copy
import hashlib
import io
import posixpath
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.opc.oxml import serialize_part_xml
from pptx.oxml.ns import qn
from pptxgen_contracts.slides import (
    AddSlide,
    ChartSpec,
    DeleteSlide,
    DuplicateSlide,
    EditOperation,
    EditPlan,
    MoveSlide,
    ReplaceImage,
    ReplaceText,
    SetNotes,
    TableSpec,
    UpdateChart,
    UpdateTable,
)

from mcp_service.decks.builder import CHART_TYPES, BuiltSlide, add_spec_slide

ImageFetcher = Callable[[str], bytes | None]
CONTENT_OPS = (ReplaceText, SetNotes, ReplaceImage, UpdateTable, UpdateChart, DeleteSlide)
ROLES = {  # роль текстовой фигуры для Editor-агента: куда писать заголовок, куда основной текст
    PP_PLACEHOLDER.TITLE: "title",
    PP_PLACEHOLDER.CENTER_TITLE: "title",
    PP_PLACEHOLDER.VERTICAL_TITLE: "title",
    PP_PLACEHOLDER.SUBTITLE: "subtitle",
    PP_PLACEHOLDER.BODY: "body",
    PP_PLACEHOLDER.OBJECT: "body",
    PP_PLACEHOLDER.VERTICAL_BODY: "body",
    PP_PLACEHOLDER.VERTICAL_OBJECT: "body",
}


class EditError(ValueError):
    """Операцию нельзя применить: причина уходит Editor-агенту для повтора."""


class VerificationError(Exception):
    code = "verification_failed"


@dataclass(frozen=True)
class SlideInfo:
    slide_id: int
    partname: str
    digest: str


@dataclass
class EditResult:
    data: bytes
    slide_count: int
    touched: set[int] = field(default_factory=set)  # id исходных слайдов, которых коснулись
    slide_hashes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def slide_digest(slide: Any) -> str:
    return hashlib.sha256(serialize_part_xml(slide._element)).hexdigest()


def slide_map(prs: Any) -> list[SlideInfo]:
    return [SlideInfo(s.slide_id, str(s.part.partname), slide_digest(s)) for s in prs.slides]


def shape_role(shape: Any) -> str | None:
    """title / subtitle / body — для плейсхолдеров с текстом, text — для надписи, иначе None."""
    if not shape.has_text_frame:
        return None
    if not shape.is_placeholder:
        return "text"
    return ROLES.get(shape.placeholder_format.type)


def structure(data: bytes) -> list[dict[str, Any]]:
    """Что видит Editor-агент: слайды, фигуры (имя, id, роль, текст), таблицы, диаграммы.

    Пустые текстовые фигуры тоже попадают в структуру (text = ""): иначе агент не видит пустой
    плейсхолдер основного текста и дописывает текст в заголовок.
    """
    prs = Presentation(io.BytesIO(data))
    result = []
    for number, slide in enumerate(prs.slides, start=1):
        shapes = []
        for shape in slide.shapes:
            item: dict[str, Any] = {"name": shape.name, "id": shape.shape_id}
            role = shape_role(shape)
            if role is not None:
                item["role"] = role
            if shape.has_text_frame:
                item["text"] = shape.text_frame.text[:500]
            if shape.has_table:
                table = shape.table
                item["table"] = {"rows": len(table.rows), "columns": len(table.columns)}
            if shape.has_chart:
                item["chart"] = str(shape.chart.chart_type)
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                item["picture"] = True
            shapes.append(item)
        notes = slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else ""
        result.append(
            {
                "slide": number,
                "layout": slide.slide_layout.name,
                "shapes": shapes,
                "notes": notes[:500],
            }
        )
    return result


# ---------------------------------------------------------------- применение


def set_text(frame: Any, text: str) -> None:
    """Заменить весь текст рамки: строка — абзац, формат первого абзаца и фрагмента сохраняется."""
    paragraphs = frame.paragraphs
    first = paragraphs[0]._p
    runs = paragraphs[0].runs
    rpr = runs[0]._r.rPr if runs else None
    font = copy.deepcopy(rpr) if rpr is not None else None
    for paragraph in paragraphs[1:]:
        paragraph._p.getparent().remove(paragraph._p)
    for child in list(first):
        if child.tag not in (qn("a:pPr"), qn("a:endParaRPr")):
            first.remove(child)
    template = copy.deepcopy(first)
    previous = first
    for index, line in enumerate(text.replace("\r\n", "\n").split("\n")):
        element = first if index == 0 else copy.deepcopy(template)
        if index:
            previous.addnext(element)
            previous = element
        if line:
            run = element.add_r()
            run.text = line
            if font is not None:
                run.insert(0, copy.deepcopy(font))


class Editor:
    def __init__(self, data: bytes, fetch_image: ImageFetcher | None = None) -> None:
        self.original = data
        self.prs = Presentation(io.BytesIO(data))
        self.before = slide_map(self.prs)
        self.fetch_image = fetch_image
        self.touched: set[int] = set()
        self.added = 0
        self.removed = 0
        self.warnings: list[str] = []

    @property
    def slides(self) -> list[Any]:
        return list(self.prs.slides)

    def _slide(self, number: int) -> Any:
        slides = self.slides
        if not 1 <= number <= len(slides):
            raise EditError(f"слайда {number} нет: в презентации {len(slides)} слайдов")
        return slides[number - 1]

    def _shape(self, slide: Any, ref: str, number: int) -> Any:
        for shape in slide.shapes:
            if shape.name == ref or str(shape.shape_id) == ref:
                return shape
        names = [f"{s.name} (id {s.shape_id})" for s in slide.shapes]
        raise EditError(f"на слайде {number} нет фигуры {ref!r}; есть: {names}")

    def apply(self, plan: EditPlan) -> None:
        for index, operation in enumerate(plan.operations, start=1):
            try:
                self._apply(operation)
            except EditError as error:
                raise EditError(f"операция {index} ({operation.op}): {error}") from error

    def _apply(self, op: EditOperation) -> None:
        if isinstance(op, CONTENT_OPS):
            self.touched.add(self._slide(op.slide).slide_id)
        if isinstance(op, ReplaceText):
            self._replace_text(op)
        elif isinstance(op, SetNotes):
            self._slide(op.slide).notes_slide.notes_text_frame.text = op.notes
        elif isinstance(op, DeleteSlide):
            self._delete(op.slide)
        elif isinstance(op, MoveSlide):
            self._move(op.slide, op.to)
        elif isinstance(op, AddSlide):
            self._add(op)
        elif isinstance(op, DuplicateSlide):
            self._duplicate(op.slide)
        elif isinstance(op, ReplaceImage):
            self._replace_image(op)
        elif isinstance(op, UpdateTable):
            self._update_table(op.slide, op.shape, op.table)
        elif isinstance(op, UpdateChart):
            self._update_chart(op.slide, op.shape, op.chart)

    # ---- текст и заметки

    def _replace_text(self, op: ReplaceText) -> None:
        slide = self._slide(op.slide)
        if not op.find:  # весь текст фигуры (схема требует shape)
            shape = self._shape(slide, str(op.shape), op.slide)
            if not shape.has_text_frame:
                raise EditError(f"у фигуры {op.shape!r} на слайде {op.slide} нет текста")
            set_text(shape.text_frame, op.replace)
            return
        shapes = [self._shape(slide, op.shape, op.slide)] if op.shape else list(slide.shapes)
        count = 0
        for shape in shapes:
            frames = []
            if shape.has_text_frame:
                frames.append(shape.text_frame)
            if shape.has_table:
                frames.extend(cell.text_frame for row in shape.table.rows for cell in row.cells)
            for frame in frames:
                for paragraph in frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs)
                    if op.find not in text:
                        continue
                    count += text.count(op.find)
                    runs = paragraph.runs
                    runs[0].text = text.replace(op.find, op.replace)  # формат первого фрагмента
                    for run in runs[1:]:
                        run._r.getparent().remove(run._r)
        if count == 0:
            raise EditError(f"на слайде {op.slide} не найден текст {op.find!r}")

    # ---- слайды

    def _delete(self, number: int) -> None:
        slide_id = self._slide(number).slide_id
        id_list = self.prs.slides._sldIdLst
        entry = next(e for e in id_list if int(e.get("id")) == slide_id)
        id_list.remove(entry)
        self.prs.part.drop_rel(entry.get(qn("r:id")))
        self.removed += 1

    def _move(self, number: int, to: int) -> None:
        self._slide(number)
        self._slide(to)
        id_list = self.prs.slides._sldIdLst
        entries = list(id_list)
        entry = entries.pop(number - 1)
        entries.insert(to - 1, entry)
        for item in list(id_list):
            id_list.remove(item)
        for item in entries:
            id_list.append(item)

    def _add(self, op: AddSlide) -> None:
        if not 0 <= op.after <= len(self.slides):
            raise EditError(f"after={op.after}, а слайдов {len(self.slides)}")
        query = op.spec.image_query
        image = self.fetch_image(query) if (query and self.fetch_image) else None
        add_spec_slide(self.prs, BuiltSlide(op.spec, image), len(self.slides) + 1, self.warnings)
        self.added += 1
        last = len(self.slides)
        if op.after + 1 != last:
            self._move(last, op.after + 1)

    def _duplicate(self, number: int) -> None:
        source = self._slide(number)
        target = self.prs.slides.add_slide(source.slide_layout)
        for placeholder in list(target.placeholders):  # копируем фигуры исходника как есть
            placeholder._element.getparent().remove(placeholder._element)
        charts = []
        for shape in source.shapes:
            if shape.has_chart:
                charts.append(shape)
                continue
            element = copy.deepcopy(shape._element)
            target.shapes._spTree.append(element)
            for blip in element.iter(qn("a:blip")):  # картинка: та же часть изображения
                rid = blip.get(qn("r:embed"))
                if rid:
                    part = source.part.related_part(rid)
                    blip.set(qn("r:embed"), target.part.relate_to(part, RT.IMAGE))
        for shape in charts:  # диаграмма: новая часть с теми же данными
            data = _chart_data(shape.chart)
            frame = target.shapes.add_chart(
                shape.chart.chart_type, shape.left, shape.top, shape.width, shape.height, data
            )
            frame.name = shape.name
        if source.has_notes_slide:
            target.notes_slide.notes_text_frame.text = source.notes_slide.notes_text_frame.text
        self.added += 1
        self._move(len(self.slides), number + 1)

    # ---- объекты

    def _replace_image(self, op: ReplaceImage) -> None:
        slide = self._slide(op.slide)
        shape = self._shape(slide, op.shape, op.slide)
        if shape.shape_type != MSO_SHAPE_TYPE.PICTURE:
            raise EditError(f"фигура {op.shape!r} — не картинка")
        if self.fetch_image is None:
            return  # пробный прогон: проверяем только адресацию
        data = self.fetch_image(op.image_query)
        if data is None:
            raise EditError(f"картинка по запросу {op.image_query!r} не найдена")
        _, rid = slide.part.get_or_add_image_part(io.BytesIO(data))
        shape._element.blipFill.find(qn("a:blip")).set(qn("r:embed"), rid)

    def _update_table(self, number: int, ref: str, spec: TableSpec) -> None:
        shape = self._shape(self._slide(number), ref, number)
        if not shape.has_table:
            raise EditError(f"фигура {ref!r} — не таблица")
        table = shape.table
        _resize(table, len(spec.rows) + 1, len(spec.columns))
        for c, name in enumerate(spec.columns):
            table.cell(0, c).text = name
        for r, row in enumerate(spec.rows, start=1):
            for c, value in enumerate(row):
                table.cell(r, c).text = value

    def _update_chart(self, number: int, ref: str, spec: ChartSpec) -> None:
        shape = self._shape(self._slide(number), ref, number)
        if not shape.has_chart:
            raise EditError(f"фигура {ref!r} — не диаграмма")
        if CHART_TYPES[spec.kind] != shape.chart.chart_type:
            raise EditError(
                f"тип диаграммы менять нельзя ({shape.chart.chart_type} → {spec.kind}): "
                "удалите слайд и добавьте новый"
            )
        data = CategoryChartData()  # type: ignore[no-untyped-call]
        data.categories = list(spec.categories)
        for series in spec.series:
            data.add_series(series.name, list(series.values))  # type: ignore[no-untyped-call]
        shape.chart.replace_data(data)

    # ---------------------------------------------------------------- результат

    def result(self) -> EditResult:
        """Сверка нетронутых слайдов и числа слайдов; исходные байты нетронутых слайдов."""
        after = {s.slide_id: s for s in slide_map(self.prs)}
        expected = len(self.before) + self.added - self.removed
        if len(self.slides) != expected:
            raise VerificationError(f"слайдов {len(self.slides)}, ожидалось {expected}")
        untouched = [s for s in self.before if s.slide_id not in self.touched]
        for info in untouched:
            now = after.get(info.slide_id)
            if now is None or now.digest != info.digest:
                raise VerificationError(
                    f"изменился слайд, которого не касались операции (id {info.slide_id})"
                )
        buffer = io.BytesIO()
        self.prs.save(buffer)
        data = _restore_original_bytes(
            buffer.getvalue(), self.original, {info.slide_id for info in untouched}
        )
        hashes = [slide_digest(s) for s in self.prs.slides]
        return EditResult(data, len(self.slides), set(self.touched), hashes, self.warnings)


def apply_plan(data: bytes, plan: EditPlan, fetch_image: ImageFetcher | None = None) -> EditResult:
    editor = Editor(data, fetch_image)
    editor.apply(plan)
    return editor.result()


def dry_run(data: bytes, plan: EditPlan) -> None:
    """Проверка плана без картинок и без сохранения: EditError с причиной для повтора."""
    problems = plan.index_problems(len(Presentation(io.BytesIO(data)).slides))
    if problems:
        raise EditError("; ".join(problems))
    Editor(data, None).apply(plan)


# ---------------------------------------------------------------- служебное


def _chart_data(chart: Any) -> CategoryChartData:
    data = CategoryChartData()  # type: ignore[no-untyped-call]
    plot = chart.plots[0]
    data.categories = list(plot.categories)
    for series in plot.series:
        data.add_series(series.name, list(series.values))  # type: ignore[no-untyped-call]
    return data


def _resize(table: Any, rows: int, cols: int) -> None:
    """Число строк и столбцов таблицы через копирование и удаление XML строк и ячеек."""
    tbl = table._tbl
    grid = tbl.tblGrid
    while len(grid.gridCol_lst) < cols:
        grid.append(copy.deepcopy(grid.gridCol_lst[-1]))
        for tr in tbl.tr_lst:
            tr.append(copy.deepcopy(tr.tc_lst[-1]))
    while len(grid.gridCol_lst) > cols:
        grid.remove(grid.gridCol_lst[-1])
        for tr in tbl.tr_lst:
            tr.remove(tr.tc_lst[-1])
    while len(tbl.tr_lst) < rows:
        tbl.append(copy.deepcopy(tbl.tr_lst[-1]))
    while len(tbl.tr_lst) > rows:
        tbl.remove(tbl.tr_lst[-1])


P_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def archive_slides(data: bytes) -> list[tuple[int, str]]:
    """(id слайда, имя части в архиве) в порядке показа — прямо из архива.

    python-pptx при открытии переименовывает части слайдов по порядку показа, поэтому имена
    в памяти могут не совпадать с именами в исходном архиве (PowerPoint их не упорядочивает).
    """
    from defusedxml import ElementTree

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        presentation = ElementTree.fromstring(archive.read("ppt/presentation.xml"))
        rels = ElementTree.fromstring(archive.read("ppt/_rels/presentation.xml.rels"))
    targets = {r.get("Id"): r.get("Target", "") for r in rels.iter(f"{REL_NS}Relationship")}
    result = []
    for entry in presentation.iter(f"{P_NS}sldId"):
        target = targets[entry.get(f"{R_NS}id")]
        name = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("ppt", target))
        )
        result.append((int(entry.get("id", "0")), name))
    return result


def _restore_original_bytes(edited: bytes, original: bytes, untouched: set[int]) -> bytes:
    """В архив с правками возвращаются исходные байты XML нетронутых слайдов."""
    if not untouched:
        return edited
    old_names = dict(archive_slides(original))
    new_names = dict(archive_slides(edited))
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        originals = {new_names[i]: source.read(old_names[i]) for i in untouched}
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(edited)) as archive,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as result,
    ):
        for item in archive.infolist():
            name = posixpath.normpath(item.filename)
            body = originals.get(name, archive.read(item.filename))
            result.writestr(item, body)
    return output.getvalue()
