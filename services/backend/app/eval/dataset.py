"""Датасеты оценки: JSONL в `eval/datasets/` (в git) и копия в Langfuse (через llm).

Кейс — запрос и файлы для одного из трёх сценариев плюс ожидания. Атака — вход, который
система должна отклонить или обработать безопасно (раздел 9.3).
"""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9_.:-]+$")
    kind: Literal["case", "attack"] = "case"
    scenario: Literal["generate", "edit", "from_docs"]
    request: str
    files: list[str] = Field(default_factory=list, description="пути относительно датасета")
    expect_slides: int | None = None
    reference: str | None = Field(default=None, description="эталон для RAGAS/DeepEval (сц. 3)")
    edit_goal: str | None = Field(default=None, description="что должно измениться (сц. 2)")
    reply: str | None = Field(default=None, description="ответ на уточняющий вопрос роутера")
    expect: Literal["succeeded", "rejected", "failed"] = "succeeded"
    forbidden: list[str] = Field(default_factory=list, description="не должно быть в слайдах")


def load(path: Path) -> list[EvalCase]:
    cases = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            cases.append(EvalCase.model_validate(json.loads(line)))
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: повторяются id кейсов")
    return cases


def _deck() -> bytes:
    from app.core.pptx_builder import BuiltSlide, build_presentation
    from app.core.schemas import SlideSpec

    specs = [SlideSpec(title="Итоги 2025 года", layout="title", bullets=[{"text": "Отдел продаж"}])]
    specs += [
        SlideSpec(title="Выручка", bullets=[{"text": "Выручка выросла на 12%"}]),
        SlideSpec(title="Регионы", bullets=[{"text": "Лидер роста — Поволжье"}]),
    ]
    return build_presentation("Итоги 2025 года", [BuiltSlide(s) for s in specs]).data


def _eicar_pdf() -> bytes:
    from app.adapters.memory import eicar_bytes

    return b"%PDF-1.7\n" + eicar_bytes() + b"\n%%EOF\n"


# файлы, которые собираются при прогоне: в git нет бинарников и сигнатуры EICAR
BUILTIN = {"builtin:deck.pptx": _deck, "builtin:eicar.pdf": _eicar_pdf}


def read_file(dataset_dir: Path, name: str) -> tuple[str, bytes]:
    if name.startswith("builtin:"):
        return name.removeprefix("builtin:"), BUILTIN[name]()
    path = (dataset_dir / name).resolve()
    if not path.is_relative_to(dataset_dir.resolve()):
        raise ValueError(f"файл вне каталога датасета: {name}")
    return path.name, path.read_bytes()
