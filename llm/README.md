# llm — Core Engine

Сервис, который выполняет задачи: генерирует презентацию с нуля (сценарий 1), правит готовую
(сценарий 2) и строит презентацию по документам пользователя (сценарий 3). Задачи приходят от
backend и worker (`POST /v1/jobs`), а ответ уходит потоком событий NDJSON.

Модели llm вызывает через сервис **models**, а инструменты (парсинг, сборка и правка `.pptx`,
картинки, поиск по чанкам) — через **mcp**. Файлы сам не читает: передаёт ключи S3. Бюджет и
учёт расхода ведёт в своей базе `llm`, чекпоинты LangGraph — в базе `checkpoints`. Трейсы,
промпты, датасеты и метрики отправляет в Langfuse.

## Два режима Core Engine

| Режим | Как работает | Код |
|---|---|---|
| `graph` (baseline) | детерминированный граф LangGraph: `ingest` → `plan` → `slide` × N → `build`; чекпоинт после каждого узла, «Продолжить» идёт с места сбоя | `core/graph.py` |
| `agent` | Deep Agent с инструментами `make_plan`, `write_slides`, `review_presentation`, `save_presentation`; если модель остановилась, ей напоминают следующий шаг, а готовую презентацию сохраняет `auto_save` | `core/agent.py` |

Шаги генерации у обоих режимов общие — `core/generation.py`. Там же проверки ответов модели:
пустые слайды, длинные заголовки, `image_query` только на английском, число слайдов из запроса,
слайды-заглушки. Плохой ответ отправляется на повтор с причиной, не больше `JSON_RETRIES` раз.

## Модули

| Модуль | Что делает |
|---|---|
| `main.py` | FastAPI: `POST /v1/jobs`, `POST /v1/tools/scan_file`, `GET /health`; heartbeat в потоке каждые 15 с |
| `engine.py` | сборка движка из настроек: генератор, граф, агент, правка, завершение |
| `core/runner.py` | выполнение задачи: этапы, лимиты, таймаут, коды ошибок |
| `core/edit_service.py` | сценарий 2: `inspect_pptx` → Editor-агент (`EditPlan`) → `edit_pptx` dry-run → применение |
| `core/ingest.py`, `core/quality.py`, `core/chunking.py`, `core/language.py` | сценарий 3: разбор → Quality Gate → чанки 300–400 токенов → индекс в Qdrant через mcp |
| `core/context.py` | поиск чанков для слайда и упаковка в ~3500 токенов (`<chunks>`) |
| `core/prompts.py`, `core/prompt_store.py` | сообщения ролям и системные промпты: версия `production` из Langfuse или встроенный текст |
| `core/injection.py` | вырезание явных prompt-инъекций из запроса и документов до модели |
| `core/structured.py` | ответ по JSON Schema с проверкой Pydantic и повторами |
| `core/finish.py` | PNG-превью и проверки новой версии |
| `gateway.py`, `clients/` | вызовы models и mcp с JWT, бюджетом, учётом и трейсом |
| `usage.py`, `db/` | база `llm`: `usage_log` и миграции; таблицы чекпойнтера в `checkpoints` |
| `tracing.py`, `langfuse_hub.py` | Langfuse: трейсы (маскирование до отправки), промпты, датасеты, оценки |
| `eval/` | оценка: датасеты, LLM-судья, RAGAS и DeepEval, отчёт, автоисправление промптов |
| `fakes.py` | детерминированные models и mcp для тестов и режима fake |

## Оценка и промпты

```bash
make eval-fake                       # конвейер оценки без ключей
make eval-stack                      # настоящие модели: graph и agent, судья, отчёт в eval/reports/stack
docker compose run --rm --no-deps llm python -m llm_engine.eval prompts push --mode stack --update
```

`prompts push --update` загружает новую версию промпта, если встроенный текст изменился. Версия
из Langfuse, в которой нет обязательных фраз (инвариантов), отбрасывается, и тогда llm берёт
встроенный текст.

## Настройки

Основные: `MODELS_URL`, `MCP_URL`, `LLM_DB_*`, `JOB_WORKERS`, `MAX_SLIDES`, `JOB_TIMEOUT_S`,
`RECURSION_LIMIT_*`, `AGENT_RECURSION_LIMIT`, `JSON_RETRIES`, `CONTEXT_BUDGET_TOKENS`,
`LANGFUSE_*`, `AUTOFIX_*`. Без `SERVICE_JWT_PRIVATE_KEY` сервис не стартует: ключ создаёт
`scripts/gen_service_keys.py`.

## Тесты

```bash
uv run pytest llm/tests                   # юнит-тесты на FakeServices
uv run pytest -m integration llm/tests    # с тестовым Postgres
```

Логи сервиса — `docker compose logs llm`. Там строки `pptxgen.*`, включая код ошибки каждой
неудачной задачи.
