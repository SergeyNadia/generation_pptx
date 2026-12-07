"""Оценка «влезает ли текст» в фигуру (раздел 5.4, проверка 4) без рендера.

[Допущение] Средняя ширина символа — 0,55 кегля (обычный шрифт с кириллицей), высота
строки — 1,2 кегля, поля фигуры — по умолчанию PowerPoint (0,1″ по бокам, 0,05″ сверху и
снизу). Кегль берётся из фрагмента текста, иначе — 40 pt для заголовка и 18 pt для текста.
Оценка консервативная: сборщик уменьшает кегль, пока текст не влезет (не меньше 12 pt);
что не влезло и так — замечание проверки. Рендер PNG проверяется отдельно.
"""

import math
from typing import Any

from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.util import Emu, Pt

CHAR_WIDTH = 0.55
LINE_HEIGHT = 1.2
INSET_X = Emu(91440)
INSET_Y = Emu(45720)
LEVEL_INDENT = Emu(342900)
MIN_PT = 12.0
TITLE_TYPES = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}


def _default_pt(shape: Any) -> float:
    if shape.is_placeholder and shape.placeholder_format.type in TITLE_TYPES:
        return 40.0
    return 18.0


def _paragraph_pt(paragraph: Any, default: float) -> float:
    sizes = [run.font.size.pt for run in paragraph.runs if run.font.size is not None]
    if sizes:
        return float(max(sizes))
    if paragraph.font.size is not None:
        return float(paragraph.font.size.pt)
    return default


def needed_height(shape: Any, scale: float = 1.0) -> int:
    """Высота текста фигуры в EMU при кегле, умноженном на scale."""
    frame = shape.text_frame
    default = _default_pt(shape)
    width = max(int(shape.width) - 2 * INSET_X, 1)
    total = 2 * INSET_Y
    for paragraph in frame.paragraphs:
        size = Pt(_paragraph_pt(paragraph, default) * scale)
        text = "".join(run.text for run in paragraph.runs)
        line_width = max(width - paragraph.level * LEVEL_INDENT, width // 3)
        per_line = max(int(line_width / (size * CHAR_WIDTH)), 1)
        lines = max(math.ceil(len(text) / per_line), 1)
        total += int(lines * size * LINE_HEIGHT)
    return total


def overflows(shape: Any) -> bool:
    if not shape.has_text_frame or not shape.text_frame.text.strip():
        return False
    if shape.width is None or shape.height is None:
        return False
    return needed_height(shape) > int(shape.height)


def fit(shape: Any) -> bool:
    """Уменьшить кегль фрагментов, пока текст не влезет; True — влез."""
    if not overflows(shape):
        return True
    default = _default_pt(shape)
    while overflows(shape):
        changed = False
        for paragraph in shape.text_frame.paragraphs:
            for run in paragraph.runs:
                current = run.font.size.pt if run.font.size is not None else default
                if current - 2 >= MIN_PT:
                    run.font.size = Pt(current - 2)
                    changed = True
        if not changed:
            return False
    return True
