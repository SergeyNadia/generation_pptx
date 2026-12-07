"""Этап 12: режим C (библиотека) — пример из examples/ работает и даёт настоящий .pptx."""

import importlib.util
import io
from pathlib import Path

from pptx import Presentation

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
    assert len(Presentation(io.BytesIO(data)).slides) == 4
