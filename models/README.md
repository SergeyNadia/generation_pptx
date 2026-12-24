# models

Единственный сервис, который обращается к моделям. Ключи провайдеров (OpenRouter и др.) есть
только у него. Запросы принимает только от llm, по JWT; в токене передаётся остаток бюджета
запуска.

## Роли

| Роль | Для чего | Переменные |
|---|---|---|
| `orchestrator` | план презентации, Editor-агент, Deep Agent | `ORCHESTRATOR_*` |
| `slide-writer` | текст одного слайда (SlideSpec) | `SLIDE_WRITER_*` |
| `judge` | LLM-судья оценки; должен быть из другого семейства моделей, иначе `/health` помечает его `fail` | `JUDGE_*` |
| `embeddings` | dense-векторы чанков и запросов (OpenRouter или локально через fastembed) | `EMBEDDINGS_*`, `DENSE_DIM` |

Кроме dense, models считает sparse BM25 и ColBERT (`COLBERT_MODEL`, `COLBERT_DIM`) — локально.
Модели скачиваются при сборке образа (`docker/prefetch_models.py`).

В одной роли может быть несколько моделей (деплойментов): `SLIDE_WRITER_MODEL=a,b`, веса —
`*_WEIGHTS`. Деплоймент, ответивший 429 или 5xx, ставится на паузу на `DEPLOYMENT_COOLDOWN_S`
(`routing.py`). `*_MAX_TOKENS` ограничивает длину ответа роли (0 — без ограничения).

## API

| Путь | Что делает |
|---|---|
| `POST /v1/chat` | ответ роли, по JSON Schema (structured output) |
| `POST /v1/chat/completions` | OpenAI-совместимый вход для Deep Agent, RAGAS и DeepEval |
| `POST /v1/encode` | векторы: dense, sparse, ColBERT |
| `POST /v1/tokens` | подсчёт токенов |
| `GET /health` | готовность ролей и моделей |

## Модули

| Модуль | Что делает |
|---|---|
| `main.py` | FastAPI, JWT llm → models, проверка бюджета из токена |
| `service.py` | роль → пул деплойментов, векторы, токены |
| `roles.py`, `routing.py` | реестр ролей из окружения, выбор деплоймента, пауза после сбоев |
| `provider.py` | HTTP к OpenAI-совместимому API; режим `fake` — детерминированные ответы по схеме |
| `vectors.py`, `tokens.py` | dense, BM25, ColBERT; подсчёт токенов |

`LLM_PROVIDER_MODE=fake` — режим без ключей, подходит для разработки и тестов.

## Тесты

```bash
uv run pytest models/tests
```
