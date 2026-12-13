# Изменения

Формат — [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/), версии — SemVer.
Подробности решений по этапам — в [docs/journal.md](docs/journal.md).

## [Unreleased]

Архитектура по трём схемам (карта системы, сквозной путь запроса, внутренние конвейеры),
замечания преподавателя по структуре и связям сервисов, падение CI во frontend.

### Изменено
- Сервисы и связи (карта уровня 1): frontend → backend (только он); backend/worker → llm
  (Core Engine) → models (все модели) и mcp (инструменты); mcp → backend за решением о доступе.
  models и mcp принимают только llm, llm — только backend и worker, `/internal/authz/check` —
  только mcp. mcp моделей не вызывает.
- llm — Core Engine: LangGraph и Deep Agents, Quality Gate, чанкование, правка, промпты и
  трейсы Langfuse, автоисправление промптов, оценка (судья, RAGAS, DeepEval). Код перенесён из
  backend (`app/core/{graph,generation,agent,…}`, `app/eval`) в `llm/llm_engine`.
- Задача: backend собирает `JobRequest` и вызывает llm `POST /v1/jobs` (JWT: owner_id, run_id,
  job_id, бюджет); llm отвечает потоком NDJSON (этапы, итоги Quality Gate по документам,
  result или error, heartbeat). id презентации и версий выдаёт backend детерминированно от
  id задачи; ключи версий в итоге сверяются. Занятые слоты llm — 503 `busy`, задача
  возвращается в очередь; повтор продолжает граф с чекпоинта.
- Бюджет и учёт — в llm (база `llm`, `usage_log`): шлюз проверяет остаток до вызова и кладёт
  его в JWT для models; models без состояния и отказывает при нулевом остатке. Deep Agent
  ходит в models `/v1/chat/completions` с той же проверкой и учётом.
- Чекпоинты LangGraph — в базе `checkpoints` у llm (роль `llm_user`); у backend доступа к ней нет.
- Сервис llm прежней версии переименован в models (`models/models_service`).
- mcp — инструменты: scan_file, parse_document, render_preview, check_pptx, build_pptx,
  inspect_pptx, edit_pptx, find_image; Retriever index_chunks / search_chunks (векторы
  приходят от llm, текст чанка — в payload Qdrant); сборка и правка `.pptx` перенесены из
  backend в `mcp/mcp_service/decks`.
- Чанки больше не хранятся в Postgres (миграция app `0004`): текст — в Qdrant, в базе app
  остаётся связь slide_sources.
- Права backend по действиям инструментов (`tool.*`, `rag.index`, `rag.search`, `eval.*`) и
  сценарию задачи; бюджета в ответе нет.
- Структура репозитория: код сервиса — в своей папке в корне (`frontend/`, `backend/`, `llm/`,
  `models/`, `mcp/`, а также `lb/`, `redis/`, `postgres/`, `qdrant/`, `seaweedfs/`), Dockerfile —
  в `<сервис>/docker/Dockerfile`; один `compose.yaml` (14 сервисов, 14 сетей).
- Переменные: новые `LLM_JWT_PRIVATE_KEY`/`LLM_JWT_PUBLIC_KEY`, `MODELS_REPLICAS`,
  `LLM_JOB_WORKERS`; `REDIS_LLM_PASSWORD` → `REDIS_MODELS_PASSWORD`,
  `LLM_PREFETCH_DENSE_MODEL` → `MODELS_PREFETCH_DENSE_MODEL` (`make env` переносит значения).
- Файлы и превью отдаёт backend (`/versions/{id}/file`, `/versions/{id}/previews/{n}`,
  ETag); SeaweedFS наружу не публикуется, подписанных ссылок больше нет.
- mypy: битый импорт своего пакета — ошибка (`ignore_missing_imports` только для сторонних
  пакетов без типов).

### Добавлено
- Очередь задач Redis Streams и сервис worker (подтверждение после завершения, повторная
  выдача упавших, dead letter, 503 при переполнении).
- Балансировщики nginx: api-lb, llm-lb, models-lb, mcp-lb; реплики backend, worker, llm,
  models, mcp.
- Кэширование в Redis: векторы (models), результаты поиска и решения о доступе (mcp); лимит
  попыток входа общий для всех реплик. ACL Redis на каждый сервис.
- Langfuse как хранилище промптов и датасетов: llm берёт production-версию промпта (с
  проверкой обязательных фрагментов и запасным встроенным текстом); метрики по версиям
  промптов; автоисправление промптов (`make autofix`, шаг в ночной оценке), кандидата
  проверяет инструмент mcp `check_prompt`.
- Инструмент mcp `put_eval_file` (только право eval): файлы кейсов оценки идут тем же путём,
  что загрузки задачи.
- `scripts/gen_service_keys.py` (`make env`): ключи Ed25519 и пароли в `.env`, дополнение
  существующего `.env`, перенос переименованных переменных.
- Миграции под advisory-блокировкой Postgres (одновременный старт реплик).
- Сквозные тесты цепочки в одном процессе (`tests/stack.py`): backend → llm → models и mcp →
  backend.

### Исправлено
- CI, задание frontend: e2e-backend Playwright не находил `uvicorn` — окружение
  синхронизируется пакетом `pptxgen-backend`, сервер запускается через
  `uv run --package pptxgen-backend`.
- Повтор записи итога задачи с тем же id презентации в Postgres давал IntegrityError
  вместо `AlreadyExistsError`.

## [0.1.0] - 2026-12-07

Первый релиз: все этапы плана (0–12) реализованы и проверены тестами; на машине с Docker
остаются пункты [Проверить] из журнала.

### Добавлено
- Семь сервисов в одном `docker-compose.yml` и одном `.env`: frontend (Next.js), backend
  (FastAPI), postgres (три базы), mcp, llm, qdrant, seaweedfs; сети по матрице доступа.
- Сценарий 1: презентация из текста — граф LangGraph (план → слайды → сборка) с чекпоинтами
  и продолжением после сбоя; режим Deep Agent над теми же функциями.
- Сценарий 2: правка `.pptx` белым списком из 9 операций, сверка хэшей XML нетронутых
  слайдов, версии и откат.
- Сценарий 3: презентация по документам — Docling, Quality Gate, чанкование, гибридный
  поиск (dense + BM25 + ColBERT) в Qdrant, привязка слайдов к источникам.
- Security Gate (42 атаки, ClamAV), роутер с уточняющими вопросами, бюджет 0,20 USD на
  задачу, учёт расхода, трейсы Langfuse с маскированием.
- Рендер PNG-превью (LibreOffice), детерминированные проверки файла, подписанные ссылки.
- Интерфейс: вход, запросы с файлами, статусы по SSE, превью, версии, правка.
- Оценка: датасеты кейсов и атак, LLM-судья по рубрике, RAGAS и DeepEval со сверкой,
  сравнение graph и agent, отчёт о стоимости (`make eval-fake`, `make eval-stack`).
- Режим B: вход по ключу сервиса (`X-Api-Key` + `X-Owner-Id`); режим C: пример
  библиотеки `examples/library_mode.py`.
- Резервные копии и восстановление (`scripts/backup.py`), нагрузочный и долгий тест
  (`scripts/load_test.py`), CI: security, nightly-eval, release (образы в GHCR).

### Безопасность
- Чек-лист OWASP Top 10 for LLM (2025) с тестами на каждый риск — `docs/security.md`.
- Ограничение попыток входа (429), CSP с nonce и заголовки безопасности во frontend.
