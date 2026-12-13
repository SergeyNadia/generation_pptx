"""Чанкование документа (раздел 5.2): элементы Docling → чанки 300–400 токенов.

Шаги:
1. Очистка: колонтитулы, номера страниц, строки, повторяющиеся на многих страницах, пустое.
2. Структура: элемент от HierarchicalChunker (mcp) = кандидат с путём заголовков.
3. Таблица режется по группам строк, шапка столбцов — в каждом куске.
4. Текст длиннее максимума: семантическое разбиение по провалам близости соседних
   предложений (эмбеддинги считает llm), затем страховка по токенам — упаковка предложений
   с перекрытием в одно предложение. Перекрытие только здесь: смысловые границы естественные.
5. Склейка мелких соседей под одним заголовком до целевого размера.
6. Дедупликация по хэшу нормализованного текста.
7. Метаданные: путь заголовков, страницы, тип, язык, токены.
8. Два представления: для эмбеддинга — путь заголовков + текст, для слайда — чистый текст.

Токены считает llm токенайзером модели эмбеддингов (`count`), один пакетный запрос на
набор текстов. Сумма токенов частей с запасом на разделитель — оценка сверху для склейки;
в конце все чанки пересчитываются целиком, и превысившие максимум режутся ещё раз.
"""

import hashlib
import itertools
import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

from pptxgen_contracts.parsed import ParsedElement

from llm_engine.core.language import detect_language

TokenCounter = Callable[[list[str]], list[int]]
Embedder = Callable[[list[str]], list[list[float]]]

FURNITURE_LABELS = frozenset({"page_header", "page_footer"})
_PAGE_NUMBER = re.compile(
    r"^\s*[-–—]?\s*(?:(?:стр(?:аница)?|с|page|p)\.?\s*)?\d{1,4}"
    r"(?:\s*(?:из|/|of)\s*\d{1,4})?\s*[-–—]?\s*$",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"»”)]*\s+(?=[\"«„“(\[A-ZА-ЯЁ0-9—–-])|\n+")
_NORMALIZE = re.compile(r"[\W_]+", re.UNICODE)
_WORDS = re.compile(r"\S+\s*")
SEPARATOR_TOKENS = 1
MAX_HEADINGS = 4
HEADING_CHARS = 120


@dataclass(frozen=True)
class ChunkingConfig:
    target_min: int = 300
    target_max: int = 400
    min_tokens: int = 80
    max_tokens: int = 512  # не больше лимита входа модели эмбеддингов
    semantic_sigma: float = 1.0  # граница — близость соседей ниже «среднее − σ·k»
    semantic_min_sentences: int = 4
    repeated_line_min_pages: int = 3
    repeated_line_share: float = 0.5


@dataclass(frozen=True)
class ChunkDraft:
    text: str
    headings: tuple[str, ...]
    pages: tuple[int, ...]
    element_type: str
    tokens: int
    split: str  # structure | semantic | forced | table | merged
    language: str | None = None
    embed_tokens: int = 0

    @property
    def embed_text(self) -> str:
        return embedding_text(self.headings, self.text)

    @property
    def text_hash(self) -> str:
        return text_hash(self.text)


def embedding_text(headings: Sequence[str], text: str) -> str:
    """Представление для эмбеддинга: путь заголовков + текст (шаг 8)."""
    path = " / ".join(h.strip() for h in headings if h.strip())
    return f"{path}\n{text}" if path else text


def text_hash(text: str) -> str:
    normalized = _NORMALIZE.sub(" ", text.lower().replace("ё", "е")).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()


def normalize_headings(headings: Sequence[str]) -> list[str]:
    """Путь заголовков: последние MAX_HEADINGS, каждый не длиннее HEADING_CHARS.

    Docling иногда принимает абзац за заголовок — без обрезки такой «заголовок» съел бы
    бюджет токенов всех чанков раздела.
    """
    cleaned = [" ".join(h.split()) for h in headings if h.strip()]
    trimmed = [h if len(h) <= HEADING_CHARS else h[: HEADING_CHARS - 1] + "…" for h in cleaned]
    return trimmed[-MAX_HEADINGS:]


def is_page_number(text: str) -> bool:
    return bool(_PAGE_NUMBER.match(text))


def split_sentences(text: str) -> list[str]:
    """Предложения как срезы исходного текста: склейка соседних срезов возвращает текст."""
    pieces: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(text):
        end = match.end()
        if text[start:end].strip():
            pieces.append(text[start:end])
        start = end
    if text[start:].strip():
        pieces.append(text[start:])
    return pieces


def clean(elements: Sequence[ParsedElement], config: ChunkingConfig) -> list[ParsedElement]:
    """Шаг 1: колонтитулы, номера страниц, повторяющиеся на страницах строки, пустое."""
    total_pages = max((p for e in elements for p in e.pages), default=0)
    line_pages: dict[str, set[int]] = {}
    for element in elements:
        if element.type != "table" and "\n" not in element.text.strip():
            key = text_hash(element.text)
            if len(element.text) <= 100:
                line_pages.setdefault(key, set()).update(element.pages)
    repeated = {
        key
        for key, pages in line_pages.items()
        if len(pages) >= config.repeated_line_min_pages
        and total_pages
        and len(pages) / total_pages >= config.repeated_line_share
    }
    result: list[ParsedElement] = []
    for element in elements:
        if element.labels and set(element.labels) <= FURNITURE_LABELS:
            continue
        element = element.model_copy(update={"headings": normalize_headings(element.headings)})
        if element.type == "table":
            if any(cell.strip() for row in element.rows for cell in row):
                result.append(element)
            continue
        text = element.text.strip()
        if not text or is_page_number(text):
            continue
        if len(text) <= 100 and text_hash(text) in repeated:
            continue
        result.append(element)
    return result


@dataclass
class _Tokens:
    count: TokenCounter
    cache: dict[str, int] = field(default_factory=dict)

    def __call__(self, texts: Sequence[str]) -> list[int]:
        missing = list(dict.fromkeys(t for t in texts if t not in self.cache))
        if missing:
            for text, value in zip(missing, self.count(missing), strict=True):
                self.cache[text] = int(value)
        return [self.cache[t] for t in texts]

    def one(self, text: str) -> int:
        return self([text])[0]


class Chunker:
    def __init__(
        self, config: ChunkingConfig, count: TokenCounter, embed: Embedder | None = None
    ) -> None:
        self.config = config
        self.tokens = _Tokens(count)
        self.embed = embed

    # ---------------------------------------------------------------- точка входа

    def chunk(self, elements: Sequence[ParsedElement]) -> list[ChunkDraft]:
        cleaned = clean(elements, self.config)
        self._prefetch(cleaned)
        pieces: list[ChunkDraft] = []
        for element in cleaned:
            if element.type == "table":
                pieces.extend(self._table(element))
            else:
                pieces.extend(self._text(element))
        merged = self._merge(pieces)
        checked = self._enforce_max(merged)
        result: list[ChunkDraft] = []
        seen: set[str] = set()
        for draft in checked:
            if draft.text_hash in seen:
                continue
            seen.add(draft.text_hash)
            result.append(replace(draft, language=detect_language(draft.text)))
        return result

    def _prefetch(self, elements: Sequence[ParsedElement]) -> None:
        """Один пакетный подсчёт: тексты элементов, предложения длинных, строки таблиц."""
        texts: list[str] = []
        for element in elements:
            texts.append(self._prefix(element.headings))
            if element.type == "table":
                texts.extend(_row(r) for r in element.rows)
                if element.caption:
                    texts.append(element.caption)
            else:
                texts.append(element.text.strip())
        self.tokens(texts)
        long_texts = [
            e.text.strip()
            for e in elements
            if e.type != "table" and self.tokens.one(e.text.strip()) > self._body_max(e.headings)
        ]
        self.tokens([s for t in long_texts for s in split_sentences(t)])

    # ---------------------------------------------------------------- бюджеты

    @staticmethod
    def _prefix(headings: Sequence[str]) -> str:
        return embedding_text(headings, "")

    def _body_max(self, headings: Sequence[str]) -> int:
        """Максимум для текста: представление для эмбеддинга (путь + текст) ≤ max_tokens."""
        prefix = self.tokens.one(self._prefix(headings)) if headings else 0
        return max(self.config.max_tokens - prefix - SEPARATOR_TOKENS, self.config.max_tokens // 2)

    def _draft(
        self,
        text: str,
        element: ParsedElement,
        split: str,
        tokens: int | None = None,
        element_type: str | None = None,
    ) -> ChunkDraft:
        return ChunkDraft(
            text=text,
            headings=tuple(element.headings),
            pages=tuple(element.pages),
            element_type=element_type or element.type,
            tokens=self.tokens.one(text) if tokens is None else tokens,
            split=split,
        )

    # ---------------------------------------------------------------- текст

    def _text(self, element: ParsedElement) -> list[ChunkDraft]:
        text = element.text.strip()
        body_max = self._body_max(element.headings)
        if self.tokens.one(text) <= body_max:
            return [self._draft(text, element, "structure")]
        sentences = self._sized_sentences(split_sentences(text), body_max)
        segments = self._semantic_segments(sentences)
        drafts: list[ChunkDraft] = []
        for segment in segments:
            total = self._sum(segment)
            if total <= body_max:
                split = "semantic" if len(segments) > 1 else "forced"
                drafts.append(self._draft("".join(segment).strip(), element, split, total))
            else:
                drafts.extend(self._pack(segment, element, body_max))
        return drafts

    def _sum(self, sentences: Sequence[str]) -> int:
        counts = self.tokens(sentences)
        return sum(counts) + SEPARATOR_TOKENS * max(len(counts) - 1, 0)

    def _sized_sentences(self, sentences: list[str], limit: int) -> list[str]:
        """Предложение длиннее лимита режется по словам (без перекрытия: граница случайна)."""
        result: list[str] = []
        for sentence in sentences:
            if self.tokens.one(sentence) <= limit:
                result.append(sentence)
                continue
            words = _WORDS.findall(sentence)
            counts = self.tokens(words)
            window: list[str] = []
            size = 0
            for word, count in zip(words, counts, strict=True):
                if window and size + count > limit:
                    result.append("".join(window))
                    window, size = [], 0
                window.append(word)
                size += count
            if window:
                result.append("".join(window))
        return result

    def _semantic_segments(self, sentences: list[str]) -> list[list[str]]:
        """Границы там, где близость соседних предложений резко падает (раздел 5.2, шаг 4)."""
        if self.embed is None or len(sentences) < self.config.semantic_min_sentences:
            return [sentences]
        try:
            vectors = self.embed([s.strip() for s in sentences])
        except Exception:  # эмбеддинги недоступны — остаётся страховка по токенам
            return [sentences]
        sims = [_cosine(a, b) for a, b in itertools.pairwise(vectors)]
        mean = sum(sims) / len(sims)
        sigma = math.sqrt(sum((s - mean) ** 2 for s in sims) / len(sims))
        threshold = mean - self.config.semantic_sigma * sigma
        segments: list[list[str]] = [[sentences[0]]]
        for sentence, sim in zip(sentences[1:], sims, strict=True):
            if sigma > 1e-6 and sim < threshold:
                segments.append([sentence])
            else:
                segments[-1].append(sentence)
        return segments

    def _pack(self, sentences: list[str], element: ParsedElement, limit: int) -> list[ChunkDraft]:
        """Страховка по токенам: окна до target_max, следующее начинается последним
        предложением предыдущего (перекрытие в одно предложение). Слишком короткий хвост
        присоединяется к предыдущему окну, если влезает в максимум."""
        goal = min(self.config.target_max, limit)
        counts = self.tokens(sentences)

        def size(window: list[int]) -> int:
            return sum(counts[i] for i in window) + SEPARATOR_TOKENS * (len(window) - 1)

        windows: list[list[int]] = []
        index = 0
        while index < len(sentences):
            window = [windows[-1][-1]] if windows else []
            while index < len(sentences) and (not window or size([*window, index]) <= goal):
                window.append(index)
                index += 1
            if windows and window == [windows[-1][-1]]:
                # перекрытие не оставило места следующему предложению — окно без перекрытия
                window = [index]
                index += 1
            windows.append(window)
        if len(windows) >= 2 and size(windows[-1]) < self.config.min_tokens:
            joined = sorted(set(windows[-2]) | set(windows[-1]))
            if size(joined) <= limit:
                windows[-2:] = [joined]
        return [
            self._draft("".join(sentences[i] for i in w).strip(), element, "forced", size(w))
            for w in windows
        ]

    # ---------------------------------------------------------------- таблицы

    def _table(self, element: ParsedElement) -> list[ChunkDraft]:
        rows = [r for r in element.rows if any(cell.strip() for cell in r)]
        header_count = element.header_rows or (1 if len(rows) >= 2 else 0)
        header, body = rows[:header_count], rows[header_count:]
        body_max = self._body_max(element.headings)
        head_lines = ([element.caption.strip()] if element.caption.strip() else []) + [
            _row(r) for r in header
        ]
        head_tokens = self._sum(head_lines) if head_lines else 0
        if head_tokens > body_max // 2:  # огромная шапка: оставляем только первую строку
            head_lines = [_row(header[0])] if header else []
            head_tokens = self._sum(head_lines) if head_lines else 0
        lines = [_row(r) for r in body]
        whole = head_lines + lines
        if not lines or self._sum(whole) <= body_max:
            return [self._draft("\n".join(whole), element, "table", self._sum(whole))]
        goal = max(min(self.config.target_max, body_max) - head_tokens, 1)
        row_limit = max(body_max - head_tokens - SEPARATOR_TOKENS, 1)
        groups: list[tuple[list[str], int]] = []
        group: list[str] = []
        size = 0
        for line in lines:
            for part in self._sized_sentences([line], row_limit):
                count = self.tokens.one(part) + SEPARATOR_TOKENS
                if group and size + count > goal:
                    groups.append((group, size))
                    group, size = [], 0
                group.append(part)
                size += count
        if group:
            groups.append((group, size))
        if len(groups) >= 2 and head_tokens + groups[-1][1] < self.config.min_tokens:
            (prev, prev_size), (last, last_size) = groups[-2], groups[-1]
            if head_tokens + prev_size + last_size <= body_max:  # короткий хвост — к предыдущей
                groups[-2:] = [(prev + last, prev_size + last_size)]
        return [
            self._draft("\n".join(head_lines + rows), element, "table", head_tokens + size)
            for rows, size in groups
        ]

    # ---------------------------------------------------------------- склейка и проверка

    def _merge(self, pieces: list[ChunkDraft]) -> list[ChunkDraft]:
        """Шаг 5: мелкие соседи под одним заголовком склеиваются до целевого размера.

        Не склеиваются таблицы (шапка и границы групп строк) и куски принудительной нарезки
        (у них своё перекрытие). Меньше min_tokens — склейка разрешена до максимума.
        """
        cfg = self.config
        result: list[ChunkDraft] = []
        for piece in pieces:
            if result and self._mergeable(result[-1], piece):
                current = result[-1]
                combined = current.tokens + SEPARATOR_TOKENS + piece.tokens
                limit = self._body_max(current.headings)
                small = current.tokens < cfg.min_tokens or piece.tokens < cfg.min_tokens
                if (combined <= cfg.target_max and current.tokens < cfg.target_min) or (
                    small and combined <= limit
                ):
                    result[-1] = ChunkDraft(
                        text=f"{current.text}\n{piece.text}",
                        headings=current.headings,
                        pages=tuple(sorted(set(current.pages) | set(piece.pages))),
                        element_type=(
                            current.element_type
                            if current.element_type == piece.element_type
                            else "text"
                        ),
                        tokens=combined,
                        split="merged",
                    )
                    continue
            result.append(piece)
        return result

    @staticmethod
    def _mergeable(a: ChunkDraft, b: ChunkDraft) -> bool:
        movable = {"structure", "semantic", "merged"}
        return a.headings == b.headings and a.split in movable and b.split in movable

    def _enforce_max(self, drafts: list[ChunkDraft]) -> list[ChunkDraft]:
        """Точный пересчёт представлений для эмбеддинга; превысившие максимум режутся."""
        if not drafts:
            return []
        exact = self.tokens([d.embed_text for d in drafts] + [d.text for d in drafts])
        embed_counts, text_counts = exact[: len(drafts)], exact[len(drafts) :]
        result: list[ChunkDraft] = []
        for draft, embed_tokens, tokens in zip(drafts, embed_counts, text_counts, strict=True):
            if embed_tokens <= self.config.max_tokens:
                result.append(replace(draft, tokens=tokens, embed_tokens=embed_tokens))
                continue
            limit = max(self._body_max(draft.headings) - (embed_tokens - self.config.max_tokens), 1)
            parts = self._sized_sentences(split_sentences(draft.text), limit)
            source = ParsedElement(
                type="text", text="", headings=list(draft.headings), pages=list(draft.pages)
            )
            for piece in self._pack(parts, source, limit):
                retyped = replace(piece, element_type=draft.element_type)
                result.append(replace(retyped, embed_tokens=self.tokens.one(retyped.embed_text)))
        return result


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(" ".join(c.replace("|", "/").split()) for c in cells) + " |"


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def counts_summary(drafts: Sequence[ChunkDraft]) -> dict[str, int]:
    return dict(Counter(d.split for d in drafts))
