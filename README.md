# pptxgen

Генератор и редактор презентаций. Выход всегда `.pptx` и PNG-превью слайдов.
Монорепозиторий: четырнадцать сервисов, один `compose.yaml`, один `.env`, папка на каждый сервис.
Архитектура — по трём схемам: карта системы, сквозной путь запроса, внутренние конвейеры.

| Сервис | Что делает | Реплики | Порт |
|---|---|---|---|
| frontend | Next.js + TypeScript: вход, чат, загрузка, превью; ходит только в backend | 1 | 127.0.0.1:3000 |
| api-lb | nginx: балансировщик backend, закрывает `/internal/*` | 1 | 127.0.0.1:8000 |
| backend | FastAPI: JWT пользователя, Security Gate, роутер, запуск задач в llm, отдача `.pptx` и PNG, решение о доступе для mcp (`/internal/authz/check`) | 2 | — |
| worker | образ backend: берёт задачи из очереди Redis Streams, запускает их в llm, записывает итог | 2 | — |
| postgres | один сервис, три базы: app (backend), llm и checkpoints (llm) | 1 | — |
| redis | очередь задач, лимит попыток входа, кэши mcp и models; ACL на сервис | 1 | — |
| llm-lb | nginx: балансировщик llm | 1 | — |
| llm | Core Engine: LangGraph и Deep Agents, Quality Gate, чанкование, бюджет и учёт (база llm), чекпоинты (база checkpoints), Langfuse (трейсы, промпты, датасеты, метрики, autofix), оценка (судья, RAGAS, DeepEval) | 2 | — |
| models-lb | nginx: балансировщик models | 1 | — |
| models | все модели: orchestrator, slide-writer, judge, эмбеддинги dense, sparse BM25, ColBERT; пулы деплойментов, ключи, OpenRouter | 2 | — |
| mcp-lb | nginx: балансировщик mcp | 1 | — |
| mcp | инструменты: scan_file, parse_document, render_preview, check_pptx, build_pptx, inspect_pptx, edit_pptx, find_image; Retriever (index_chunks, search_chunks); ClamAV, Docling, LibreOffice; моделей не вызывает | 1 | — |
| qdrant | точки чанков: векторы (dense, sparse, ColBERT) и текст в payload; доступен только из mcp | 1 | — |
| seaweedfs | файлы по S3 API; наружу не открыт — файлы отдаёт backend | 1 | — |

Путь запроса: браузер → frontend → api-lb → backend → (очередь) → worker → llm-lb → llm.
llm вызывает модели (models-lb → models) и инструменты (mcp-lb → mcp); mcp спрашивает у
backend, разрешено ли действие, и кэширует ответ. Векторы чанков считает models, а пишет и
ищет в Qdrant Retriever в mcp. Между сервисами — короткие JWT (Ed25519, ключ у каждого
сервиса, 60 с):

| Кто принимает | От кого | Право (scope) |
|---|---|---|
| llm | backend, worker | `jobs` (задача), `scan` (антивирус загрузки) |
| models | только llm | `models`; в токене — остаток бюджета запуска |
| mcp | только llm | `tools`, `eval` (только прогон оценки) |
| backend `/internal/authz/check` | только mcp | `authz` |

Архитектура и план по этапам — в файле проекта `pptxgen_claude_project_context.md`
(см. [docs/README.md](docs/README.md)); решения по ходу реализации — в [docs/journal.md](docs/journal.md).

| Документ | О чём |
|---|---|
| [docs/deploy.md](docs/deploy.md) | Внедрение: режимы A (приложение), B (REST с ключом сервиса), C (библиотека) |
| [docs/operations.md](docs/operations.md) | Эксплуатация: состояние, резервные копии, обновление и откат, нагрузка |
| [docs/security.md](docs/security.md) | Чек-лист OWASP Top 10 for LLM с тестами на каждый риск |
| [docs/demo.md](docs/demo.md) | Демо-сценарий на 15 минут |
| [CHANGELOG.md](CHANGELOG.md) | Изменения по версиям |

## Быстрый старт

Нужны Docker Desktop (Windows/macOS) или Docker Engine с Compose v2 (Linux).

```powershell
# Windows PowerShell, из папки репозитория
uv run --package pptxgen-contracts python scripts/gen_service_keys.py   # .env: ключи JWT и пароли
docker compose up -d --build --wait --wait-timeout 600
docker compose ps
python scripts/check_stack.py   # все реплики healthy, балансировщики, JWT, сети, секреты
```

```bash
# Linux / macOS
make env && make up && make stack-check
```

Откройте http://localhost:3000. API backend (через api-lb): http://localhost:8000/health.

`scripts/gen_service_keys.py` (`make env`) создаёт `.env` из шаблона: пары ключей Ed25519
для backend, worker, llm и mcp, случайные значения вместо `change-me`. На существующем `.env`
он только дописывает недостающие переменные и ключи, переносит значения переименованных
(`REDIS_LLM_PASSWORD` → `REDIS_MODELS_PASSWORD`, `LLM_PREFETCH_DENSE_MODEL` →
`MODELS_PREFETCH_DENSE_MODEL`) и комментирует устаревшие — ваши значения не меняются, сами
значения на экран не выводятся. Число реплик — `BACKEND_REPLICAS`, `WORKER_REPLICAS`,
`LLM_REPLICAS`, `MODELS_REPLICAS`, `MCP_REPLICAS`; одновременных задач в реплике llm —
`LLM_JOB_WORKERS`.

`LLM_PROVIDER_MODE=fake` в `.env` — режим без ключей провайдера (детерминированные ответы).
Для настоящих моделей впишите `OPENROUTER_API_KEY` и модели ролей и поставьте `real`.

## Проверки

| Что | make | без make |
|---|---|---|
| Python-зависимости | `make sync` | `uv sync --all-packages --frozen` |
| Юнит-тесты и политика compose | `make test` | `uv run pytest` |
| ruff, mypy, compose config | `make lint` | `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy …`, `docker compose --env-file .env.example config -q` |
| Dockerfile | `make lint-docker` | `hadolint */docker/Dockerfile` |
| Секреты в рабочей копии | `make secrets` | `gitleaks dir . --config .gitleaks.toml` |
| Frontend | `make fe-check` | в `frontend`: `npm ci`, `npm run lint`, `npm run typecheck`, `npm test`, `npm run build` |
| Поднятый стек | `make stack-check` | `python scripts/check_stack.py` |

Метки pytest: `integration` (нужны TEST_* адреса Postgres, S3, Qdrant, Redis), `security`,
`stack` и `live` (по умолчанию не запускаются).
Что нужно каждой группе тестов и почему тест пропущен — в [tests/README.md](tests/README.md).
На Windows часть тестов mcp помечена «только Linux» — их запускают в WSL или в CI.

### Интеграционные тесты

Тесты с меткой `integration` работают с настоящими Postgres, Qdrant, SeaweedFS и Redis, собранными
из наших `*/docker/Dockerfile`. Они пересоздают базы `app`, `checkpoints`, `llm` —
поэтому поднимаются отдельные тестовые контейнеры, а не рабочий стек:

```bash
make test-infra-up
eval "$(python scripts/wait_test_infra.py --export)"
make test-integration
make test-infra-down
```

### Поиск на настоящих моделях (этап 5)

В CI поиск проверяется на детерминированных fake-векторах. Качество настоящих моделей
на русском — отдельный ручной тест на эталонном наборе
(`mcp/tests/fixtures/golden_search.json`, recall@5 по четырём стратегиям ретривера mcp):

```bash
make test-infra-up && eval "$(python scripts/wait_test_infra.py --export)"
export EMBEDDINGS_BASE_URL=local EMBEDDINGS_MODEL=intfloat/multilingual-e5-large
export COLBERT_MODEL=lightonai/mLateOn FASTEMBED_CACHE=~/.cache/pptxgen-fastembed
make test-live-search      # первый запуск скачивает модели с Hugging Face (~3,5 ГБ)
```

### Данные переживают перезапуск

```bash
python scripts/check_stack.py --persistence full   # метка → down → up → метка на месте
```

## Оценка качества (этап 11)

```bash
make eval-fake    # mini + атаки в режиме fake: проверка конвейера, отчёт в eval/reports/fake
make eval-stack   # на поднятом стенде: кейсы + атаки, graph и agent, судья, оценки в Langfuse
# RAGAS и DeepEval: EVAL_FRAMEWORKS=true в .env, пересобрать llm, затем
make eval-stack ARGS=--frameworks
```

Роль `judge` должна быть из другого семейства моделей, чем orchestrator и slide-writer, —
иначе models пометит её `fail`, и прогон не стартует. Отчёт: `report.md` (сравнение режимов,
метрики, кейсы) и `report.json`.

### Промпты, датасеты и автоисправление в Langfuse

Системные промпты (`plan.system`, `slide-writer.system`, `editor.system`, `agent.system`,
`judge.system`) живут в Langfuse; llm берёт версию с меткой `production` (кэш 60 с) и
откатывается на встроенный текст, если версии нет или в ней нет обязательных фрагментов. Датасеты кейсов и атак, оценки судьи и метрики по версиям промптов — тоже в
Langfuse.

```bash
make prompts-push                    # встроенные промпты и датасеты → Langfuse (production)
make autofix PROMPT=slide-writer.system   # прогон → кандидат → проверка в mcp → прогон → решение
make eval-autofix-fake               # то же в режиме fake, без Langfuse
```

Автоисправление (autofix-агент в llm): по провалам прогона llm просит модель исправить промпт,
инструмент mcp `check_prompt` проверяет кандидата (переменные `{{…}}` и обязательные фрагменты
на месте), llm сохраняет его с меткой
`candidate`; после повторного прогона кандидат получает `production`, только если все атаки
отражены, средняя оценка выросла не меньше чем на `AUTOFIX_MIN_GAIN` и ни одна метрика не
упала больше чем на `AUTOFIX_MAX_DROP`. Ночная оценка делает это сама.

## Эксплуатация (этап 12)

```bash
make backup                      # резервная копия в backups/<время>
make restore DIR=backups/<время> # восстановление (данные заменяются)
make load-test ARGS="--users 10 --jobs 3"   # нагрузка на стенд в режиме fake
```

Релиз: тег `vX.Y.Z` (версия совпадает с `pyproject.toml`, `package.json` и `CHANGELOG.md`)
→ задание `release` публикует образы в `ghcr.io/<владелец>/pptxgen/*` и GitHub Release.
Ночная оценка на настоящих моделях — `.github/workflows/nightly-eval.yml` (нужны секреты
`OPENROUTER_API_KEY`, `LANGFUSE_*` и переменные моделей ролей).

## Структура

```text
generation_pptx/
├── docs/                документация: журнал решений, внедрение, эксплуатация, безопасность, демо
├── frontend/            код фронтенда (Next.js) + docker/Dockerfile
├── backend/             код бэкенда (FastAPI, worker, Security Gate, роутер) + docker/Dockerfile
├── llm/                 Core Engine (граф, Deep Agent, Quality Gate, Langfuse, оценка) + docker/Dockerfile
├── models/              сервис моделей (роли, пулы деплойментов, векторы) + docker/Dockerfile
├── mcp/                 инструменты (презентации, Docling, ClamAV, Retriever) + docker/Dockerfile
├── lb/ redis/ postgres/ qdrant/ seaweedfs/
│                        инфраструктурные сервисы: только docker/ (Dockerfile и конфиг образа)
├── libs/contracts/      общие Pydantic-контракты API между сервисами (не сервис)
├── compose.yaml         единственный compose (14 сервисов, 14 сетей, 4 тома)
├── .env.example         шаблон единого .env
├── pyproject.toml       uv workspace: libs/contracts, backend, llm, models, mcp
├── scripts/             gen_service_keys.py, check_stack.py, backup.py, load_test.py, langfuse_dump.py, …
├── tests/               политика compose, гигиена репозитория, сквозные тесты сервисов
├── eval/                датасеты и отчёты оценки
├── examples/            library_mode.py — режим C (библиотека)
├── README.md
└── .gitignore
```

Тесты каждого сервиса лежат в его папке (`backend/tests`, `llm/tests`, `models/tests`, `mcp/tests`,
`frontend/tests` и `frontend/e2e`); в корневой `tests/` — только то, что затрагивает несколько
сервисов. Python-сервисы собираются из корня репозитория
(`docker build -f backend/docker/Dockerfile .`): им нужны `uv.lock` и `libs/contracts`.

### Описание папок

У каждой папки есть свой `README.md`: что делает сервис, из чего состоит, какие настройки и
как его проверять.

| Папка | README |
|---|---|
| frontend | [frontend/README.md](frontend/README.md) |
| backend (и worker) | [backend/README.md](backend/README.md) |
| llm — Core Engine | [llm/README.md](llm/README.md) |
| models | [models/README.md](models/README.md) |
| mcp | [mcp/README.md](mcp/README.md) |
| общие контракты | [libs/contracts/README.md](libs/contracts/README.md) |
| балансировщики | [lb/README.md](lb/README.md) |
| postgres, redis, qdrant, seaweedfs | [postgres](postgres/README.md), [redis](redis/README.md), [qdrant](qdrant/README.md), [seaweedfs](seaweedfs/README.md) |
| scripts, tests, eval, examples, docs | [scripts](scripts/README.md), [tests](tests/README.md), [eval](eval/README.md), [examples](examples/README.md), [docs](docs/README.md) |

## Если что-то не поднимается

- **Порт занят** (3000, 8000): освободите порт или поменяйте левую часть `ports` в compose.
- **backend, llm или mcp не стартуют: «нет ключа … gen_service_keys»:** в `.env` нет ключей JWT —
  запустите `make env` (или `uv run --package pptxgen-contracts python scripts/gen_service_keys.py`)
  и `docker compose up -d`.
- **503 с `Retry-After` на `POST /jobs`:** очередь задач заполнена (`QUEUE_MAX_LENGTH`) —
  добавьте `WORKER_REPLICAS` или подождите.
- **Redis отвечает `NOPERM`:** у сервиса свой пользователь ACL с доступом только к своим
  префиксам; пароли `REDIS_*_PASSWORD` в `.env` должны совпадать с теми, с которыми создан
  контейнер redis (`docker compose up -d --force-recreate redis`).
- **Docker Hub недоступен:** задайте зеркало в Docker Desktop → Settings → Docker Engine
  (`"registry-mirrors"`) и повторите `docker compose up -d --build`.
- **Postgres не принимает новые пароли из .env:** init-скрипт выполняется только при первом
  запуске с пустым томом. Скрипт идемпотентный, поэтому новые пароли можно применить без потери
  данных: `docker compose exec postgres sh /docker-entrypoint-initdb.d/00-init.sh`,
  затем `docker compose restart backend worker llm`. После обновления до версии, где базу
  checkpoints ведёт llm, этот шаг обязателен: скрипт передаёт базу и её таблицы роли `llm_user`.
- **mcp падает с «коллекция chunks: dense: размерность …»:** в `.env` поменяли `DENSE_DIM` или
  `COLBERT_DIM` при уже созданной коллекции. Векторы разной размерности несовместимы: удалите
  том `qdrant_data` и переиндексируйте документы.
- **Shell-скрипты с CRLF:** `.gitattributes` держит LF; если файлы скопированы мимо git,
  пересохраните `*/docker/**/*.sh` с окончаниями строк LF.
