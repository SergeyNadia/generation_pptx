"""Этап 5: кодировщики (BM25 со стеммингом, fake dense/ColBERT, провайдер) и передача матриц."""

import json
import math

import httpx
import pytest
from models_service.roles import build_roles
from models_service.settings import Settings
from models_service.vectors import (
    Bm25Encoder,
    FakeColbert,
    FakeDense,
    ProviderDense,
    term_index,
    terms,
)
from pptxgen_contracts.vectors import decode_matrix, encode_matrix
from pydantic import SecretStr


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (
        math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    )


# ---------------------------------------------------------------- термины и BM25


def test_russian_morphology_maps_to_one_stem() -> None:
    assert terms("выручка") == terms("выручки") == terms("Выручку") == ["выручк"]
    assert terms("удовлетворённость") == terms("удовлетворенность")


def test_stopwords_dropped_numbers_and_english_kept() -> None:
    assert terms("и в на по для the of") == []
    assert terms("рост на 12% в 2025") == ["рост", "12", "2025"]
    assert terms("Running companies CRM") == ["run", "compani", "crm"]


def test_term_index_is_stable_uint32() -> None:
    index = term_index("выручк")
    assert index == term_index("выручк")
    assert 0 <= index < 2**32
    assert index != term_index("прибыл")


def test_bm25_document_vector() -> None:
    encoder = Bm25Encoder()
    vector = encoder.document("Выручка выросла. Выручка компании выросла на 12%.")
    assert vector["indices"] == sorted(set(vector["indices"]))
    assert len(vector["indices"]) == len(vector["values"])
    weights = dict(zip(vector["indices"], vector["values"], strict=True))
    assert weights[term_index("выручк")] > weights[term_index("компан")] > 0


def test_bm25_length_normalization() -> None:
    encoder = Bm25Encoder(avg_len=10)
    short = encoder.document("выручка")
    long = encoder.document("выручка " + " ".join(f"слово{i}" for i in range(40)))
    index = term_index("выручк")
    w_short = dict(zip(short["indices"], short["values"], strict=True))[index]
    w_long = dict(zip(long["indices"], long["values"], strict=True))[index]
    assert w_short > w_long


def test_bm25_query_uses_same_terms_with_unit_weights() -> None:
    encoder = Bm25Encoder()
    query = encoder.query("выручки выручки компании")
    assert query["indices"] == sorted([term_index("выручк"), term_index("компан")])
    assert query["values"] == [1.0, 1.0]
    assert set(query["indices"]) <= set(encoder.document("Выручка компании")["indices"])


def test_bm25_empty_text_gives_empty_vector() -> None:
    assert Bm25Encoder().document("и в на") == {"indices": [], "values": []}


# ---------------------------------------------------------------- fake dense и ColBERT


async def test_fake_dense_shape_and_similarity() -> None:
    encoder = FakeDense(256)
    (a, b, c), tokens, cost = await encoder.embed(
        ["Выручка компании выросла", "выручки компании растут", "Склад в Казани"], "document"
    )
    assert len(a) == 256
    assert math.isclose(sum(v * v for v in a), 1.0, rel_tol=1e-9)
    assert cosine(a, b) > cosine(a, c)
    assert tokens > 0
    assert cost == 0


def test_fake_colbert_vector_per_term() -> None:
    encoder = FakeColbert(64)
    [matrix] = encoder.documents(["Выручка компании выросла"])
    assert len(matrix) == 1 + len(terms("Выручка компании выросла"))
    assert all(len(row) == 64 for row in matrix)
    assert encoder.query("выручка") == encoder.query("выручки")


# ---------------------------------------------------------------- передача матриц llm → mcp


def test_matrix_roundtrip_float16() -> None:
    rows = [[0.1, -0.25, 0.5], [1.0, 0.0, -1.0]]
    encoded = encode_matrix(rows)
    assert encoded["dtype"] == "float16"
    assert encoded["shape"] == [2, 3]
    decoded = decode_matrix(encoded)
    for row, back in zip(rows, decoded, strict=True):
        for value, restored in zip(row, back, strict=True):
            assert abs(value - restored) < 1e-3


def test_matrix_encoding_is_compact() -> None:
    # настоящие ColBERT-векторы плотные: 400 токенов × 128 чисел
    rows = [[math.sin(i * 128 + j) / 11 for j in range(128)] for i in range(400)]
    assert len(json.dumps(encode_matrix(rows))) < len(json.dumps(rows)) / 4


def test_plain_lists_are_accepted() -> None:
    assert decode_matrix([[1, 2], [3, 4]]) == [[1.0, 2.0], [3.0, 4.0]]


@pytest.mark.parametrize(
    "broken",
    [
        {"dtype": "float32", "shape": [1, 2], "b64": "AAAAAA=="},
        {"dtype": "float16", "shape": [2, 2], "b64": "AAAAAA=="},
        {"dtype": "float16", "shape": [1, 2], "b64": "не base64!"},
    ],
)
def test_bad_matrix_rejected(broken: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        decode_matrix(broken)  # type: ignore[arg-type]


@pytest.mark.parametrize("rows", [[], [[1.0, 2.0], [3.0]]])
def test_encode_rejects_empty_and_ragged(rows: list[list[float]]) -> None:
    with pytest.raises(ValueError):
        encode_matrix(rows)


# ---------------------------------------------------------------- dense через провайдера


def provider(handler: object, dim: int = 3) -> ProviderDense:
    settings = Settings(
        openrouter_api_key=SecretStr("sk-or-v1-shared"), embeddings_model="openai/emb-3"
    )
    role = build_roles(settings)["embeddings"]
    return ProviderDense(role, dim, 10, httpx.MockTransport(handler))  # type: ignore[arg-type]


async def test_provider_dense_request_and_order() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0, 0.0]},
                    {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                ],
                "usage": {"prompt_tokens": 7, "cost": 0.00001},
            },
        )

    vectors, tokens, cost = await provider(handler).embed(["а", "б"], "document")
    assert vectors == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    assert (tokens, cost) == (7, 0.00001)
    [request] = seen
    assert str(request.url) == "https://openrouter.ai/api/v1/embeddings"
    assert request.headers["Authorization"] == "Bearer sk-or-v1-shared"
    assert json.loads(request.content) == {"model": "openai/emb-3", "input": ["а", "б"]}


async def test_provider_dense_wrong_dimension_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    with pytest.raises(ValueError, match="размерность 3"):
        await provider(handler).embed(["а"], "query")
