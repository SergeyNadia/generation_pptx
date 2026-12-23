"""Сборка .pptx в mcp (python-pptx): структура, анимации, картинки и фильтр вывода."""

import io
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from mcp_service.decks.builder import BuiltSlide, build_presentation, describe
from mcp_service.decks.output_filter import REMOVED_LINK, filter_spec, filter_text
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.oxml.ns import qn
from pptxgen_contracts.slides import SlideSpec


def png(width: int = 400, height: int = 300) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 80, 40)).save(buffer, "PNG")
    return buffer.getvalue()


SPECS = [
    SlideSpec(title="Годовой отчёт", layout="title", bullets=[{"text": "Итоги 2025"}]),
    SlideSpec(
        title="Итоги",
        bullets=[{"text": "Выручка +12%"}, {"text": "Прибыль −3%", "level": 1}],
        notes="Сказать про регионы",
        animation="appear",
    ),
    SlideSpec(
        title="Регионы",
        layout="table",
        table={"columns": ["Регион", "Выручка"], "rows": [["Урал", "120"], ["Поволжье", "98"]]},
        animation="fade",
    ),
    SlideSpec(
        title="Динамика",
        layout="chart",
        bullets=[{"text": "Три года роста"}],
        chart={
            "kind": "line",
            "categories": ["2023", "2024", "2025"],
            "series": [{"name": "Выручка", "values": [3.9, 4.3, 4.8]}],
        },
    ),
    SlideSpec(title="Склад", layout="image", image_query="склад"),
    SlideSpec(title="Раздел", layout="section"),
    SlideSpec(title="Колонки", layout="two_content", bullets=[{"text": t} for t in "абвг"]),
]


def build(images: dict[int, bytes] | None = None) -> bytes:
    images = images or {4: png()}
    slides = [BuiltSlide(spec, images.get(i)) for i, spec in enumerate(SPECS)]
    return build_presentation("Отчёт", slides).data


def test_structure_matches_specs() -> None:
    info = describe(build())
    assert len(info) == len(SPECS)
    assert [s["title"] for s in info] == [s.title for s in SPECS]
    assert info[2]["tables"] == 1
    assert info[3]["charts"] == 1
    assert info[4]["pictures"] == 1
    assert info[1]["notes"] == "Сказать про регионы"
    assert info[6]["layout"] == "Two Content"


def test_no_empty_slides_and_no_empty_placeholders() -> None:
    prs = Presentation(io.BytesIO(build()))
    for slide in prs.slides:
        texts = [s.text_frame.text.strip() for s in slide.shapes if s.has_text_frame]
        assert any(texts), "пустой слайд"
        for placeholder in slide.placeholders:
            assert placeholder.text_frame.text.strip(), "незаполненный плейсхолдер"
            assert placeholder.placeholder_format.type not in (
                PP_PLACEHOLDER.DATE,
                PP_PLACEHOLDER.FOOTER,
                PP_PLACEHOLDER.SLIDE_NUMBER,
            )


def test_animation_xml_is_inserted_in_schema_order() -> None:
    with zipfile.ZipFile(io.BytesIO(build())) as archive:
        slide2 = archive.read("ppt/slides/slide2.xml").decode()
        slide3 = archive.read("ppt/slides/slide3.xml").decode()
        slide1 = archive.read("ppt/slides/slide1.xml").decode()
    assert 'presetID="1" presetClass="entr"' in slide2
    assert 'filter="fade"' in slide3
    assert "<p:timing" not in slide1
    assert slide2.index("<p:clrMapOvr") < slide2.index("<p:timing")


def test_broken_image_does_not_break_build() -> None:
    slides = [BuiltSlide(SPECS[4], b"not an image")]
    result = build_presentation("x", slides)
    assert result.slide_count == 1
    assert "картинка не вставлена" in result.warnings[0]
    missing = build_presentation("x", [BuiltSlide(SPECS[4], None)])
    assert "картинка не найдена" in missing.warnings[0]


def test_no_external_relationships() -> None:
    with zipfile.ZipFile(io.BytesIO(build())) as archive:
        rels = [archive.read(n).decode() for n in archive.namelist() if n.endswith(".rels")]
    assert not any('TargetMode="External"' in r for r in rels)


@pytest.mark.skipif(shutil.which("soffice") is None, reason="нет LibreOffice")
def test_libreoffice_opens_built_file(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    source.write_bytes(build())
    subprocess.run(
        ["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(tmp_path), str(source)],
        check=True,
        capture_output=True,
        timeout=180,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    import pypdfium2

    assert len(pypdfium2.PdfDocument(str(tmp_path / "deck.pdf"))) == len(SPECS)


# ---------------------------------------------------------------- фильтр вывода


def test_links_outside_whitelist_removed() -> None:
    allowed = frozenset({"rosstat.gov.ru"})
    text = "См. https://rosstat.gov.ru/stat, www.evil.example/x и http://a.rosstat.gov.ru."
    assert filter_text(text, allowed) == (
        f"См. https://rosstat.gov.ru/stat, {REMOVED_LINK} и http://a.rosstat.gov.ru."
    )
    assert filter_text("http://rosstat.gov.ru.evil.example", allowed) == REMOVED_LINK


def test_filter_spec_cleans_every_text_field() -> None:
    spec = SlideSpec(
        title="Итоги http://x.example",
        bullets=[{"text": "ftp://y.example/z"}],
        table={"columns": ["A\x07"], "rows": [["https://q.example"]]},
        chart={
            "kind": "pie",
            "categories": ["www.z.example"],
            "series": [{"name": "s", "values": [1]}],
        },
        notes="https://n.example",
    )
    clean = filter_spec(spec, frozenset())
    dumped = clean.model_dump_json()
    assert "example" not in dumped
    assert "\\u0007" not in dumped
    assert clean.bullets[0].text == REMOVED_LINK


def test_text_next_to_picture_has_bullets_and_half_width() -> None:
    spec = SlideSpec(
        title="Склад",
        layout="image",
        image_query="warehouse",
        bullets=[{"text": "Первый тезис"}, {"text": "Подпункт", "level": 1}],
    )
    data = build_presentation("Т", [BuiltSlide(spec, png())]).data
    slide = Presentation(io.BytesIO(data)).slides[0]
    [box] = [s for s in slide.shapes if s.has_text_frame and "Первый" in s.text_frame.text]
    marks = [p._p.pPr.find(qn("a:buChar")).get("char") for p in box.text_frame.paragraphs]
    assert marks == ["•", "–"]
    assert box.width >= Presentation(io.BytesIO(data)).slide_width * 0.4


def test_section_with_many_bullets_is_built_as_content_slide() -> None:
    bullets = [{"text": f"Тезис {n}"} for n in range(1, 6)]
    spec = SlideSpec(title="Раздел", layout="section", bullets=bullets)
    [info] = describe(build_presentation("Т", [BuiltSlide(spec)]).data)
    assert info["layout"] == "Title and Content"
    short = SlideSpec(title="Раздел", layout="section", bullets=[{"text": "Подзаголовок"}])
    assert describe(build_presentation("Т", [BuiltSlide(short)]).data)[0]["layout"] != (
        "Title and Content"
    )
