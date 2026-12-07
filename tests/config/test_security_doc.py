"""Этап 12: чек-лист OWASP (docs/security.md) ссылается только на существующие тесты
и покрывает все десять рисков LLM Top 10."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "security.md"
REF = re.compile(r"`([\w./-]+\.py)::(test_\w+)`")


def test_every_referenced_test_exists() -> None:
    refs = REF.findall(DOC.read_text(encoding="utf-8"))
    assert len(refs) >= 40
    missing = []
    for path, name in refs:
        source = ROOT / path
        if not source.is_file() or not re.search(
            rf"^\s*(async )?def {name}\(", source.read_text(encoding="utf-8"), re.M
        ):
            missing.append(f"{path}::{name}")
    assert missing == []


def test_all_ten_llm_risks_covered() -> None:
    text = DOC.read_text(encoding="utf-8")
    for number in range(1, 11):
        section = re.search(rf"^## LLM{number:02d} · .*?(?=^## )", text, re.M | re.S)
        assert section, f"нет раздела LLM{number:02d}"
        assert "**Меры:**" in section.group(0)
        assert "**Тесты:**" in section.group(0)
