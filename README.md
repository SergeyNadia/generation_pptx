# pptxgen

Генератор и редактор презентаций. Выход всегда `.pptx` и PNG-превью слайдов.
Монорепозиторий: двенадцать сервисов, один `compose.yaml`, один `.env`, папка на каждый сервис.

| Сервис | Что делает | Реплики | Порт |
|---|---|---|---|
| frontend | Next.js + TypeScript: вход, чат, загрузка, превью; ходит только в backend | 1 | 127.0.0.1:3000 |
| api-lb | nginx: балансировщик backend, закрывает `/internal/*` | 1 | 127.0.0.1:8000 |
| backend | FastAPI: API, Security Gate, роутер, права (`/internal/authz/check`), отдача файлов | 2 | — |
| worker | исполнитель задач из очереди Redis Streams (граф, Deep Agent, превью) | 2 | — |
| postgres | один сервис, три базы: app, checkpoints, llm | 1 | — |
| redis | очередь задач, общий лимит попыток входа, кэши mcp и llm; ACL на сервис | 1 | — |
| mcp-lb | nginx: балансировщик mcp | 1 | — |
| mcp | шлюз операций с LLM и инструментами: права у backend, ретривер Qdrant, Langfuse (промпты, датасеты, метрики, автоисправление), ClamAV, Docling, LibreOffice | 1 | — |
| llm-lb | nginx: балансировщик llm | 1 | — |
| llm | сервис моделей: роли, пулы деплойментов с балансировкой и failover, бюджет, учёт, векторы | 2 | — |
| qdrant | векторы чанков (dense, sparse, ColBERT); доступен только из mcp | 1 | — |
| seaweedfs | файлы по S3 API; наружу не открыт — файлы отдаёт backend | 1 | — |

Цепочка вызовов: браузер → frontend → api-lb → backend/worker → mcp-lb → mcp → llm-lb → llm.
Между сервисами — короткие JWT (Ed25519, у каждого сервиса свой ключ, 60 с); права на каждую
операцию с моделями mcp спрашивает у backend и кэширует ответ.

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
для backend, worker и mcp, случайные значения вместо `change-me`. На существующем `.env` он
только дописывает недостающие переменные и ключи и комментирует устаревшие
(`LLM_SERVICE_TOKEN`, `MCP_SERVICE_TOKEN`, `S3_PUBLIC_ENDPOINT`, `SIGNED_URL_TTL_S`) —
ваши значения не меняются, сами значения на экран не выводятся.
Число реплик — `BACKEND_REPLICAS`, `WORKER_REPLICAS`, `MCP_REPLICAS`, `LLM_REPLICAS`.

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
# RAGAS и DeepEval: EVAL_FRAMEWORKS=true в .env, пересобрать backend, затем
make eval-stack ARGS=--frameworks
```

Роль `judge` должна быть из другого семейства моделей, чем orchestrator и slide-writer, —
иначе llm пометит её `fail`, и прогон не стартует. Отчёт: `report.md` (сравнение режимов,
метрики, кейсы) и `report.json`.

### Промпты, датасеты и автоисправление в Langfuse

Системные промпты (`plan.system`, `slide-writer.system`, `editor.system`, `agent.system`,
`judge.system`) живут в Langfuse; backend берёт версию с меткой `production` через mcp
(кэш 60 с) и откатывается на встроенный текст, если версии нет или в ней нет обязательных
фрагментов. Датасеты кейсов и атак, оценки судьи и метрики по версиям промптов — тоже в
Langfuse.

```bash
make prompts-push                    # встроенные промпты и датасеты → Langfuse (production)
make autofix PROMPT=slide-writer.system   # прогон → кандидат от mcp → прогон → решение
make eval-autofix-fake               # то же в режиме fake, без Langfuse
```

Автоисправление: mcp по провалам прогона просит модель исправить промпт, проверяет
кандидата (переменные `{{…}}` и обязательные фрагменты на месте) и сохраняет с меткой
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
├── backend/             код бэкенда (FastAPI, worker) + docker/Dockerfile
├── mcp/                 код MCP-сервиса (шлюз, ретривер, Langfuse) + docker/Dockerfile
├── llm/                 код LLM-сервиса (модели, пулы деплойментов) + docker/Dockerfile
├── lb/ redis/ postgres/ qdrant/ seaweedfs/
│                        инфраструктурные сервисы: только docker/ (Dockerfile и конфиг образа)
├── libs/contracts/      общие Pydantic-контракты API между сервисами (не сервис)
├── compose.yaml         единственный compose (12 сервисов, 10 сетей, 4 тома)
├── .env.example         шаблон единого .env
├── pyproject.toml       uv workspace: libs/contracts, backend, llm, mcp
├── scripts/             gen_service_keys.py, check_stack.py, backup.py, load_test.py, …
├── tests/               политика compose, гигиена репозитория, сквозные тесты сервисов
├── eval/                датасеты и отчёты оценки
├── examples/            library_mode.py — режим C (библиотека)
├── README.md
└── .gitignore
```

Тесты каждого сервиса лежат в его папке (`backend/tests`, `mcp/tests`, `llm/tests`,
`frontend/tests` и `frontend/e2e`); в корневой `tests/` — только то, что затрагивает несколько
сервисов. Python-сервисы собираются из корня репозитория
(`docker build -f backend/docker/Dockerfile .`): им нужны `uv.lock` и `libs/contracts`.

## Если что-то не поднимается

- **Порт занят** (3000, 8000): освободите порт или поменяйте левую часть `ports` в compose.
- **backend/mcp не стартуют: «нет ключа … gen_service_keys»:** в `.env` нет ключей JWT —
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
  затем `docker compose restart backend worker llm`.
- **mcp падает с «коллекция chunks: dense: размерность …»:** в `.env` поменяли `DENSE_DIM` или
  `COLBERT_DIM` при уже созданной коллекции. Векторы разной размерности несовместимы: удалите
  том `qdrant_data` и переиндексируйте документы.
- **Shell-скрипты с CRLF:** `.gitattributes` держит LF; если файлы скопированы мимо git,
  пересохраните `*/docker/**/*.sh` с окончаниями строк LF.
