"""Режим C (библиотека): пример из examples/ проходит Security Gate, роутер и запись итога
задачи через порт LlmClient (фейк llm отдаёт заготовку OOXML с нужным числом слайдов)."""

import importlib.util
import io
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_library_mode_example() -> None:
    spec = importlib.util.spec_from_file_location(
        "library_mode", ROOT / "examples" / "library_mode.py"
    )
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = module.make_presentation("host-user-1", "Сделай презентацию на 4 слайда про режим C")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        slides = [n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
    assert len(slides) == 4
