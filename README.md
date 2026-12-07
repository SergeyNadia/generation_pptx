# pptxgen

Генератор и редактор презентаций. Выход всегда `.pptx` и PNG-превью слайдов.
Монорепозиторий: семь сервисов, один `docker-compose.yml`, один `.env`, папка на каждый сервис.

| № | Сервис | Что делает | Порт |
|---|---|---|---|
| 1 | frontend | Next.js + TypeScript: вход, чат, загрузка, превью | 127.0.0.1:3000 |
| 2 | backend | FastAPI: API, Security Gate, роутер, Core Engine, сборка .pptx | 127.0.0.1:8000 |
| 3 | postgres | один сервис, три базы: app, checkpoints, llm | — |
| 4 | mcp | MCP-сервер инструментов: ClamAV, Docling, LibreOffice, банк картинок, Qdrant | — |
| 5 | llm | роли моделей, бюджет, учёт расхода, токенайзеры, векторы; единственный клиент mcp | — |
| 6 | qdrant | векторы чанков (dense, sparse, ColBERT); доступен только из mcp | — |
| 7 | seaweedfs | файлы по S3 API; браузер скачивает по подписанным ссылкам | 127.0.0.1:8333 |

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
Copy-Item .env.example .env     # затем замените все change-me в .env
docker compose up -d --build --wait --wait-timeout 600
docker compose ps
python scripts/check_stack.py   # 7 healthy, сети и секреты по матрице доступа
```

```bash
# Linux / macOS
make env && make up && make stack-check
```

Откройте http://localhost:3000. API backend: http://localhost:8000/health.

`LLM_PROVIDER_MODE=fake` в `.env` — режим без ключей провайдера (детерминированные ответы).
Для настоящих моделей впишите `OPENROUTER_API_KEY` и модели ролей и поставьте `real`.

## Проверки

| Что | make | без make |
|---|---|---|
| Python-зависимости | `make sync` | `uv sync --all-packages --frozen` |
| Юнит-тесты и политика compose | `make test` | `uv run pytest` |
| ruff, mypy, compose config | `make lint` | `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy …`, `docker compose --env-file .env.example config -q` |
| Dockerfile | `make lint-docker` | `hadolint services/*/Dockerfile` |
| Секреты в рабочей копии | `make secrets` | `gitleaks dir . --config .gitleaks.toml` |
| Frontend | `make fe-check` | в `services/frontend`: `npm ci`, `npm run lint`, `npm run typecheck`, `npm test`, `npm run build` |
| Поднятый стек | `make stack-check` | `python scripts/check_stack.py` |

Метки pytest: `integration` (нужны TEST_* адреса Postgres, S3, Qdrant), `security`,
`stack` и `live` (по умолчанию не запускаются).

### Интеграционные тесты

Тесты с меткой `integration` работают с настоящими Postgres, Qdrant и SeaweedFS, собранными
из наших `services/*/Dockerfile`. Они пересоздают базы `app`, `checkpoints`, `llm` —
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
(`services/llm/tests/fixtures/golden_search.json`, recall@5 по четырём стратегиям):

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
docker-compose.yml   единственный compose (7 сервисов, 6 сетей, 3 тома)
.env.example         шаблон единого .env
pyproject.toml       uv workspace: libs/contracts, services/backend, services/llm, services/mcp
services/<сервис>/   код, Dockerfile и тесты сервиса
libs/contracts/      общие Pydantic-контракты API между сервисами
scripts/             check_stack.py, backup.py, load_test.py, e2e_backend.py, set_env.py
examples/            library_mode.py — режим C (библиотека)
tests/               политика compose, гигиена репозитория, сквозные тесты
docs/                журнал решений, внедрение, эксплуатация, безопасность, демо
eval/                датасеты и отчёты оценки (этап 11)
```

## Если что-то не поднимается

- **Порт занят** (3000, 8000, 8333): освободите порт или поменяйте левую часть `ports` в compose.
- **Docker Hub недоступен:** задайте зеркало в Docker Desktop → Settings → Docker Engine
  (`"registry-mirrors"`) и повторите `docker compose up -d --build`.
- **Postgres не принимает новые пароли из .env:** init-скрипт выполняется только при первом
  запуске с пустым томом. Скрипт идемпотентный, поэтому новые пароли можно применить без потери
  данных: `docker compose exec postgres sh /docker-entrypoint-initdb.d/00-init.sh`,
  затем `docker compose restart backend llm`.
- **mcp падает с «коллекция chunks: dense: размерность …»:** в `.env` поменяли `DENSE_DIM` или
  `COLBERT_DIM` при уже созданной коллекции. Векторы разной размерности несовместимы: удалите
  том `qdrant_data` и переиндексируйте документы.
- **Shell-скрипты с CRLF:** `.gitattributes` держит LF; если файлы скопированы мимо git,
  пересохраните `services/**/*.sh` с окончаниями строк LF.
