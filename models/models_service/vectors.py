"""Три вектора чанка (раздел 5.2): dense, sparse BM25 и ColBERT.

- sparse — BM25 по словам с русским и английским стеммингом Snowball, считается здесь же;
  IDF добавляет Qdrant (модификатор IDF), поэтому в векторе только частотная часть BM25;
- dense — роль embeddings: OpenAI-совместимый /embeddings провайдера или локальная модель
  fastembed (EMBEDDINGS_BASE_URL=local), одна модель для документов и запросов;
- ColBERT — локальная late-interaction модель fastembed (COLBERT_MODEL), вектор на токен.

В режиме fake dense и ColBERT заменяются детерминированными хеш-векторами по основам слов:
они не понимают смысла, но лексически похожие тексты остаются похожими — поиск в CI работает.
"""

import asyncio
import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol

import httpx
import snowballstemmer

from models_service.roles import RoleConfig

Mode = Literal["document", "query"]
LOCAL = "local"  # EMBEDDINGS_BASE_URL=local — dense считается в models моделью fastembed
_WORD = re.compile(r"[^\W\d_]+|\d+", re.UNICODE)
_CYRILLIC = re.compile(r"[а-яё]")
# Стоп-слова Snowball (русский, «ё» уже заменена на «е») и частые английские служебные слова.
_STOPWORDS_TEXT = """
и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне
было вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него
до вас нибудь опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для
мы тебя их чем была сам чтоб без будто чего раз тоже себе под будет ж тогда кто этот того
потому этого какой совсем ним здесь этом один почти мой тем чтобы нее сейчас были куда зачем
всех никогда можно при наконец два об другой хоть после над больше тот через эти нас про всего
них какая много разве три эту моя впрочем хорошо свою этой перед иногда лучше чуть том нельзя
такой им более всегда конечно всю между это
the a an and or of to in on for is are was were be by with as at from that this it its
"""
STOPWORDS = frozenset(_STOPWORDS_TEXT.split())


@lru_cache(maxsize=2)
def _stemmer(language: str) -> Any:
    return snowballstemmer.stemmer(language)


def terms(text: str) -> list[str]:
    """Основы слов: нижний регистр, без стоп-слов, Snowball (русский или английский)."""
    result = []
    for word in _WORD.findall(text.lower().replace("ё", "е")):
        if word in STOPWORDS or (len(word) < 2 and not word.isdigit()):
            continue
        language = "russian" if _CYRILLIC.search(word) else "english"
        result.append(_stemmer(language).stemWord(word))
    return result


def term_index(term: str) -> int:
    """Стабильный 32-битный индекс термина (одинаковый при индексации и в запросе)."""
    return int.from_bytes(hashlib.blake2b(term.encode(), digest_size=4).digest(), "little")


class Bm25Encoder:
    def __init__(self, k1: float = 1.2, b: float = 0.75, avg_len: float = 256.0) -> None:
        self.k1, self.b, self.avg_len = k1, b, avg_len

    def document(self, text: str) -> dict[str, list[Any]]:
        counts = Counter(terms(text))
        length = sum(counts.values())
        weights: dict[int, float] = {}
        for term, tf in counts.items():
            norm = (
                tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * length / self.avg_len))
            )
            index = term_index(term)
            weights[index] = weights.get(index, 0.0) + norm
        return _sparse(weights)

    def query(self, text: str) -> dict[str, list[Any]]:
        return _sparse(dict.fromkeys((term_index(t) for t in set(terms(text))), 1.0))


def _sparse(weights: dict[int, float]) -> dict[str, list[Any]]:
    indices = sorted(weights)
    return {"indices": indices, "values": [round(weights[i], 6) for i in indices]}


# ---------------------------------------------------------------- dense и ColBERT


class DenseEncoder(Protocol):
    model: str

    async def embed(self, texts: list[str], mode: Mode) -> tuple[list[list[float]], int, float]:
        """Векторы, токены на входе, стоимость в USD."""
        ...


class ColbertEncoder(Protocol):
    model: str

    def documents(self, texts: list[str]) -> list[list[list[float]]]: ...
    def query(self, text: str) -> list[list[float]]: ...


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def _hashed(term: str, dim: int, salt: str) -> tuple[int, float]:
    digest = hashlib.blake2b(f"{salt}:{term}".encode(), digest_size=8).digest()
    return int.from_bytes(digest[:4], "little") % dim, 1.0 if digest[4] % 2 else -1.0


class FakeDense:
    """Хеширование признаков по основам слов: лексическая близость без модели."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.model = f"fake/dense-{dim}"

    def vector(self, text: str) -> list[float]:
        values = [0.0] * self.dim
        for term in terms(text) or ["∅"]:
            index, sign = _hashed(term, self.dim, "dense")
            values[index] += sign
        return _normalize(values)

    async def embed(self, texts: list[str], mode: Mode) -> tuple[list[list[float]], int, float]:
        return [self.vector(t) for t in texts], sum(len(terms(t)) for t in texts), 0.0


class FakeColbert:
    """Вектор на каждую основу слова (плюс вектор-маркер), сравнение MaxSim в Qdrant."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.model = f"fake/colbert-{dim}"

    def _token(self, term: str) -> list[float]:
        values = [0.0] * self.dim
        for salt in ("a", "b", "c"):
            index, sign = _hashed(term, self.dim, salt)
            values[index] += sign
        return _normalize(values)

    def _matrix(self, text: str) -> list[list[float]]:
        return [self._token(t) for t in ["[CLS]", *terms(text)[:500]]]

    def documents(self, texts: list[str]) -> list[list[list[float]]]:
        return [self._matrix(t) for t in texts]

    def query(self, text: str) -> list[list[float]]:
        return self._matrix(text)


class ProviderDense:
    """OpenAI-совместимый POST {base_url}/embeddings роли embeddings (OpenRouter и др.)."""

    def __init__(self, role: RoleConfig, dim: int, timeout_s: float, transport: Any = None) -> None:
        self.role = role
        self.dim = dim
        self.model = role.model
        self.client = httpx.AsyncClient(timeout=timeout_s, transport=transport)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def embed(self, texts: list[str], mode: Mode) -> tuple[list[list[float]], int, float]:
        response = await self.client.post(
            f"{self.role.base_url}/embeddings",
            json={"model": self.role.model, "input": texts},
            headers={"Authorization": f"Bearer {self.role.api_key.get_secret_value()}"},
        )
        response.raise_for_status()
        data = response.json()
        items = sorted(data.get("data", []), key=lambda item: item.get("index", 0))
        vectors = [list(map(float, item["embedding"])) for item in items]
        if len(vectors) != len(texts) or any(len(v) != self.dim for v in vectors):
            raise ValueError(
                f"провайдер вернул векторы не той формы (ожидалась размерность {self.dim})"
            )
        usage = data.get("usage") or {}
        return vectors, int(usage.get("prompt_tokens") or 0), float(usage.get("cost") or 0.0)


class LocalDense:
    """Локальная модель fastembed (например, intfloat/multilingual-e5-large, 1024)."""

    def __init__(self, model: str, dim: int, cache_dir: str | None) -> None:
        from fastembed import TextEmbedding

        self.model = model
        self.dim = dim
        self._embedding = TextEmbedding(model, cache_dir=cache_dir)
        self._e5 = "e5" in model.lower()
        self._tokenizer: Any = None

    def count_tokens(self, texts: list[str]) -> list[int]:
        """Токены текста токенайзером модели, без обрезки по лимиту входа (с CLS и SEP)."""
        if self._tokenizer is None:
            from tokenizers import Tokenizer

            source = self._embedding.model.tokenizer  # type: ignore[attr-defined]
            tokenizer = Tokenizer.from_str(source.to_str())
            tokenizer.no_truncation()
            tokenizer.no_padding()
            self._tokenizer = tokenizer
        prefix = "passage: " if self._e5 else ""
        return [len(e.ids) for e in self._tokenizer.encode_batch([prefix + t for t in texts])]

    def probe(self) -> list[float]:
        return [float(v) for v in next(iter(self._embedding.embed(["passage: проверка"])))]

    async def embed(self, texts: list[str], mode: Mode) -> tuple[list[list[float]], int, float]:
        prefix = ("query: " if mode == "query" else "passage: ") if self._e5 else ""
        prepared = [prefix + t for t in texts]
        vectors = await asyncio.to_thread(
            lambda: [list(map(float, v)) for v in self._embedding.embed(prepared)]
        )
        return vectors, sum(len(terms(t)) for t in texts), 0.0


class FastembedColbert:
    def __init__(self, model: str, cache_dir: str | None) -> None:
        from fastembed import LateInteractionTextEmbedding

        self.model = model
        self._embedding = LateInteractionTextEmbedding(model, cache_dir=cache_dir)

    def documents(self, texts: list[str]) -> list[list[list[float]]]:
        return [m.tolist() for m in self._embedding.embed(texts)]

    def query(self, text: str) -> list[list[float]]:
        matrix = next(iter(self._embedding.query_embed(text)))
        return [list(map(float, row)) for row in matrix]


# ---------------------------------------------------------------- сборка по настройкам


@dataclass
class Encoders:
    bm25: Bm25Encoder
    dense: DenseEncoder | None  # None — роль embeddings не настроена или модель не загрузилась
    colbert: ColbertEncoder | None


def make_encoders(
    mode: str,
    embeddings: RoleConfig,
    dense_dim: int,
    colbert_dim: int,
    colbert_model: str,
    cache_dir: str | None,
    timeout_s: float,
) -> tuple[Encoders, dict[str, str]]:
    """Кодировщики и их статус для /health; локальные модели проверяются пробным вектором."""
    if mode == "fake":
        return Encoders(Bm25Encoder(), FakeDense(dense_dim), FakeColbert(colbert_dim)), {
            "dense": "fake",
            "colbert": "fake",
        }
    status: dict[str, str] = {}
    dense: DenseEncoder | None = None
    if not embeddings.configured:
        status["dense"] = "not_configured"
    elif embeddings.base_url == LOCAL:
        try:
            local = LocalDense(embeddings.model, dense_dim, cache_dir)
            status["dense"] = _probe_width(local.probe(), dense_dim)
            dense = local if status["dense"] == "ok" else None
        except Exception as error:
            status["dense"] = f"fail: {type(error).__name__}"
    else:
        dense = ProviderDense(embeddings, dense_dim, timeout_s)
        status["dense"] = "ok"  # размерность проверяется на каждом ответе провайдера

    colbert: ColbertEncoder | None = None
    try:
        model = FastembedColbert(colbert_model, cache_dir)
        status["colbert"] = _probe_width(model.query("проверка"), colbert_dim)
        colbert = model if status["colbert"] == "ok" else None
    except Exception as error:
        status["colbert"] = f"fail: {type(error).__name__}"
    return Encoders(Bm25Encoder(), dense, colbert), status


def _probe_width(vector: list[float] | list[list[float]], expected: int) -> str:
    first = vector[0] if vector and isinstance(vector[0], list) else vector
    width = len(first) if isinstance(first, list) else 0
    return "ok" if width == expected else f"fail: размерность {width}, в .env {expected}"
