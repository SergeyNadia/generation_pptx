"""Этап 6: свойства чанков (раздел 5.2).

Размер в пределах максимума, ни один текст не потерян, шапка таблицы в каждом чанке таблицы,
колонтитулы и номера страниц выброшены, перекрытие только при принудительной нарезке,
склейка мелких соседей под одним заголовком, дедупликация. Токены в тестах — слова.
"""

import itertools
import re

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from llm_engine.core.chunking import (
    ChunkDraft,
    Chunker,
    ChunkingConfig,
    clean,
    embedding_text,
    is_page_number,
    split_sentences,
)
from pptxgen_contracts.parsed import ParsedElement

CONFIG = ChunkingConfig(target_min=30, target_max=40, min_tokens=8, max_tokens=60)
WORD = re.compile(r"[^\W_]+", re.UNICODE)


def words(texts: list[str]) -> list[int]:
    return [len(t.split()) for t in texts]


def chunker(embed: object = None, config: ChunkingConfig = CONFIG) -> Chunker:
    return Chunker(config, words, embed)  # type: ignore[arg-type]


def text(content: str, headings: list[str] | None = None, **extra: object) -> ParsedElement:
    return ParsedElement(type="text", text=content, headings=headings or ["Отчёт"], **extra)


def sentence(topic: str, n: int, length: int = 6) -> str:
    return (
        f"{topic.capitalize()} пункт{n} " + " ".join(f"{topic}{n}x{i}" for i in range(length)) + "."
    )


def assert_within_max(chunks: list[ChunkDraft], config: ChunkingConfig = CONFIG) -> None:
    for chunk in chunks:
        assert words([chunk.embed_text])[0] <= config.max_tokens, chunk


# ---------------------------------------------------------------- шаг 1: очистка


def test_page_numbers_recognized() -> None:
    for value in ["5", "- 12 -", "Стр. 3 из 10", "стр 4", "Page 7 of 9", "с. 2", "3/10"]:
        assert is_page_number(value), value
    for value in ["5 причин роста", "Таблица 3", "2025 год стал рекордным"]:
        assert not is_page_number(value), value


def test_headers_footers_and_repeated_lines_dropped() -> None:
    body = [text(f"Содержательный абзац номер {p} про выручку.", pages=[p]) for p in range(1, 7)]
    noise = [
        ParsedElement(type="text", text="Колонтитул", labels=["page_header"], pages=[1]),
        text("Стр. 2 из 6", pages=[2]),
        text("   ", pages=[3]),
        *[text("ООО «Ромашка» — конфиденциально", pages=[p]) for p in range(1, 6)],
    ]
    cleaned = clean(body + noise, CONFIG)
    assert [e.text for e in cleaned] == [e.text for e in body]
    chunks = chunker().chunk(body + noise)
    joined = " ".join(c.text for c in chunks)
    assert "Колонтитул" not in joined
    assert "Ромашка" not in joined
    assert "Стр. 2" not in joined


def test_line_repeated_on_few_pages_is_kept() -> None:
    elements = [text("Итоги года", pages=[1]), text("Итоги года", pages=[9])]
    elements += [text(f"абзац {p}", pages=[p]) for p in range(1, 11)]
    assert any(e.text == "Итоги года" for e in clean(elements, CONFIG))


# ---------------------------------------------------------------- шаги 2, 7, 8


def test_short_element_is_one_chunk_with_two_representations() -> None:
    [chunk] = chunker().chunk([text("Выручка выросла на 12%.", ["Отчёт", "1. Итоги"], pages=[4])])
    assert chunk.text == "Выручка выросла на 12%."
    assert chunk.embed_text == "Отчёт / 1. Итоги\nВыручка выросла на 12%."
    assert (chunk.headings, chunk.pages, chunk.split) == (("Отчёт", "1. Итоги"), (4,), "structure")
    assert chunk.tokens == 4


def test_long_heading_paths_are_trimmed() -> None:
    long_heading = "Очень длинный ошибочный заголовок " * 20
    headings = ["A", "B", "C", "D", "E", long_heading]
    [chunk] = chunker().chunk([text("Короткий текст.", headings)])
    assert len(chunk.headings) == 4
    assert chunk.headings[0] == "C"
    assert len(chunk.headings[-1]) <= 120


# ---------------------------------------------------------------- шаг 3: таблицы


def table(rows: int, header_rows: int = 1) -> ParsedElement:
    header = [["Регион", "Год", "Выручка"]][:header_rows]
    body = [[f"регион{i}", str(2000 + i), f"{i * 10} млн"] for i in range(rows)]
    return ParsedElement(
        type="table",
        rows=header + body,
        header_rows=header_rows,
        headings=["Отчёт", "Таблица 1"],
        caption="Выручка по регионам",
    )


def test_table_split_by_row_groups_with_header_in_each() -> None:
    chunks = chunker().chunk([table(60)])
    assert len(chunks) > 1
    assert_within_max(chunks)
    seen: list[str] = []
    for chunk in chunks:
        lines = chunk.text.split("\n")
        assert lines[0] == "Выручка по регионам"
        assert lines[1] == "| Регион | Год | Выручка |"
        assert chunk.element_type == "table"
        seen.extend(lines[2:])
    assert seen == [f"| регион{i} | {2000 + i} | {i * 10} млн |" for i in range(60)]


def test_small_table_stays_whole_and_unmerged() -> None:
    elements = [text("Короткое пояснение."), table(3), text("Ещё абзац.")]
    elements[1] = elements[1].model_copy(update={"headings": ["Отчёт"]})
    chunks = chunker().chunk(elements)
    tables = [c for c in chunks if c.element_type == "table"]
    assert len(tables) == 1
    assert tables[0].text.count("\n") == 4  # подпись, шапка, 3 строки


def test_table_without_header_flags_uses_first_row() -> None:
    element = table(80).model_copy(update={"header_rows": 0, "caption": ""})
    for chunk in chunker().chunk([element]):
        assert chunk.text.split("\n")[0] == "| Регион | Год | Выручка |"


# ---------------------------------------------------------------- шаг 4: длинный текст


def long_text(topics: list[str], per_topic: int = 8) -> str:
    return " ".join(sentence(t, n) for t in topics for n in range(per_topic))


def test_forced_split_overlaps_by_one_sentence() -> None:
    content = long_text(["выручка"], per_topic=20)
    chunks = chunker().chunk([text(content)])
    assert len(chunks) > 2
    assert all(c.split == "forced" for c in chunks)
    assert_within_max(chunks)
    for prev, nxt in itertools.pairwise(chunks):
        prev_sentences, next_sentences = split_sentences(prev.text), split_sentences(nxt.text)
        assert prev_sentences[-1].strip() == next_sentences[0].strip()
        earlier = {s.strip() for s in prev_sentences[:-1]}
        assert not earlier & {s.strip() for s in next_sentences}


def topic_embedder(texts: list[str]) -> list[list[float]]:
    return [[1.0, 0.0] if "выручка" in t.lower() else [0.0, 1.0] for t in texts]


def test_semantic_split_at_topic_boundary_without_overlap() -> None:
    content = long_text(["выручка", "склад"], per_topic=4)
    chunks = chunker(topic_embedder).chunk([text(content)])
    assert [c.split for c in chunks] == ["semantic", "semantic"]
    assert "склад" not in chunks[0].text.lower()
    assert "выручка" not in chunks[1].text.lower()
    assert not set(split_sentences(chunks[0].text)) & set(split_sentences(chunks[1].text))


def test_semantic_segment_longer_than_max_gets_forced_split() -> None:
    content = long_text(["выручка"], per_topic=20) + " " + long_text(["склад"], per_topic=2)
    chunks = chunker(topic_embedder).chunk([text(content)])
    assert {c.split for c in chunks} >= {"forced"}
    assert "склад" in chunks[-1].text
    assert "выручка" not in chunks[-1].text.lower()
    assert_within_max(chunks)


def test_embedding_failure_falls_back_to_forced() -> None:
    def broken(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("llm недоступен")

    chunks = chunker(broken).chunk([text(long_text(["выручка", "склад"], per_topic=8))])
    assert all(c.split == "forced" for c in chunks)


def test_sentence_longer_than_max_is_cut_by_words() -> None:
    monster = " ".join(f"слово{i}" for i in range(200)) + "."
    chunks = chunker().chunk([text(monster)])
    assert_within_max(chunks)
    assert " ".join(c.text for c in chunks).split() == monster.split() or all(
        w in " ".join(c.text for c in chunks) for w in monster.split()
    )


# ---------------------------------------------------------------- шаги 5 и 6


def test_small_neighbours_under_same_heading_are_merged() -> None:
    paragraphs = [text(f"Абзац {i} " + "слово " * 8) for i in range(12)]
    other = [text("Отдельный раздел " + "слово " * 8, ["Отчёт", "2. Риски"])]
    chunks = chunker().chunk(paragraphs + other)
    first = [c for c in chunks if c.headings == ("Отчёт",)]
    assert len(first) < len(paragraphs)
    assert all(c.tokens <= CONFIG.target_max for c in first)
    assert chunks[-1].headings == ("Отчёт", "2. Риски")  # другой заголовок не склеен


def test_tiny_chunk_merged_even_above_target() -> None:
    big = text("Большой " + "слово " * 37)
    tiny = text("Хвост.")
    [chunk] = chunker().chunk([big, tiny])
    assert chunk.text.endswith("Хвост.")


def test_duplicates_removed() -> None:
    repeated = "Политика конфиденциальности действует с 2025 года."
    elements = [
        text(repeated, ["A"]),
        text("Другое.", ["B"]),
        text(repeated.upper(), ["C"]),
    ]
    chunks = chunker().chunk(elements)
    assert sum(1 for c in chunks if "конфиденциальности" in c.text.lower()) == 1


def test_language_detected_per_chunk() -> None:
    chunks = chunker().chunk(
        [
            text("Выручка компании выросла благодаря продажам в регионах страны.", ["A"]),
            text("Revenue of the company grew thanks to the sales in the regions.", ["B"]),
        ]
    )
    assert [c.language for c in chunks] == ["ru", "en"]


# ---------------------------------------------------------------- свойства на случайных данных

word_st = st.sampled_from(["выручка", "склад", "рост", "прибыль", "риск", "план", "цена", "2025"])
sentence_st = st.lists(word_st, min_size=1, max_size=25).map(
    lambda ws: " ".join(ws).capitalize() + "."
)
paragraph_st = st.lists(sentence_st, min_size=1, max_size=30).map(" ".join)
headings_st = st.sampled_from([["Отчёт"], ["Отчёт", "Итоги"], ["Отчёт", "Риски"], []])
table_st = st.builds(
    lambda n, h: ParsedElement(
        type="table",
        rows=[["Колонка", "Значение"]] + [[f"строка{i}", f"знач{i}"] for i in range(n)],
        header_rows=1,
        headings=h,
    ),
    st.integers(min_value=0, max_value=80),
    headings_st,
)
element_st = st.one_of(
    st.builds(
        lambda t, h: ParsedElement(type="text", text=t, headings=h), paragraph_st, headings_st
    ),
    table_st,
)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(element_st, min_size=1, max_size=12), st.booleans())
def test_chunk_invariants(elements: list[ParsedElement], semantic: bool) -> None:
    chunks = chunker(topic_embedder if semantic else None).chunk(elements)
    assert_within_max(chunks)
    produced = {w.lower() for c in chunks for w in WORD.findall(c.text)}
    for element in clean(elements, CONFIG):
        cells = [cell for row in element.rows for cell in row]
        source = element.text if element.type == "text" else " ".join(cells)
        assert {w.lower() for w in WORD.findall(source)} <= produced
    for chunk in chunks:
        assert chunk.text.strip()
        if chunk.element_type == "table" and "| Колонка | Значение |" not in chunk.text:
            pytest.fail(f"нет шапки: {chunk.text[:80]}")
    assert len({c.text_hash for c in chunks}) == len(chunks)


def test_embedding_text_helper() -> None:
    assert embedding_text([], "x") == "x"
    assert embedding_text(["A", " ", "B"], "x") == "A / B\nx"
