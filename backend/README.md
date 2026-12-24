# backend

FastAPI-сервис, через который в систему попадает всё, что приходит от пользователя. Из того же
образа запускается и **worker** (`python -m app.worker`).

backend отвечает за пользователей, загрузку файлов, задачи, версии презентаций и выдачу файлов.
Модели и `.pptx` он не трогает: задачу выполняет сервис llm. Ещё backend решает, разрешена ли
операция, когда об этом спрашивает mcp (`/internal/authz/check`).

## Что делает

| Шаг | Где в коде |
|---|---|
| Регистрация и вход: пароли argon2id, JWT пользователя (HS256), лимит попыток входа | `app/security/auth.py`, `app/security/ratelimit.py` |
| Security Gate: размер, тип, число файлов, zip-бомбы — до сохранения и до роутера | `app/security/gate.py` |
| Загрузка в карантин SeaweedFS, антивирус через llm (`/v1/tools/scan_file`) | `app/core/jobs.py` |
| Роутер на правилах, без LLM: генерация, правка, генерация по документам или вопрос пользователю | `app/core/router.py` |
| Очередь задач (Redis Streams): лимит длины, повтор при сбое, `jobs:dead` | `app/core/queue.py` |
| Запуск задачи в llm (`POST /v1/jobs`, поток NDJSON), запись итога и версий | `app/core/execution.py`, `app/adapters/llm_client.py` |
| Решение о доступе для mcp: владелец, ключи S3, действие | `app/core/authz.py`, `app/api/internal.py` |
| База `app` (SQLAlchemy + Alembic), во всех таблицах `owner_id` | `app/db/` |

Порты и адаптеры: `app/core/ports.py` задаёт интерфейсы `Repository`, `FileStore` и `LlmClient`.
Их реализации — `app/adapters/sql_repository.py`, `s3_filestore.py` и `llm_client.py`, а фейки
для тестов — `memory.py`.

## API

Полная схема — `http://localhost:8000/docs` на поднятом стенде.

| Путь | Что делает |
|---|---|
| `POST /auth/register`, `POST /auth/login`, `GET /auth/me` | пользователь и JWT |
| `POST /jobs` (multipart: `text`, `files[]`, `engine`) | новая задача |
| `GET /jobs`, `GET /jobs/{id}`, `/documents`, `/events` (SSE) | состояние задачи |
| `POST /jobs/{id}/reply`, `POST /jobs/{id}/resume` | ответ на вопрос роутера, продолжить упавшую задачу |
| `GET /presentations`, `GET /presentations/{id}` | презентации и версии |
| `POST /presentations/{id}/edit`, `/rollback` | правка текущей версии, откат |
| `GET /versions/{id}/file`, `/previews`, `/previews/{n}` | `.pptx` и PNG-превью |
| `POST /internal/authz/check` | только для mcp (JWT, scope `authz`); api-lb снаружи отвечает 404 |

Режим B (REST рядом с чужим проектом): заголовки `X-Api-Key` и `X-Owner-Id` вместо JWT
пользователя, подробности — в [docs/deploy.md](../docs/deploy.md).

## worker

`app/worker.py` берёт задачи из очереди и выполняет их в llm через тот же `JobExecutor`.
Если llm занят или поток оборвался (`busy`, `llm_unavailable`), задача не подтверждается (ACK
не ставится). После `JOB_VISIBILITY_S` её забирает другой воркер, а граф продолжает с
чекпоинта. Больше `JOB_MAX_DELIVERIES` попыток — задача становится `failed`. В SeaweedFS
воркер не ходит: он не в сети `storage`.

## Настройки

Задаются в `.env` и передаются через `compose.yaml`; описание — `app/settings.py`. Основные:
`PG_*`, `APP_DB_*`, `S3_*`, `LLM_URL`, `REDIS_URL`, `JWT_SECRET`, `SERVICE_ACCESS_KEY`,
`MAX_FILES`, `MAX_FILE_MB`, `BUDGET_USD`, `JOB_TIMEOUT_S`, `CORE_ENGINE`
(`graph` или `agent`), `QUEUE_MAX_LENGTH`.

## Запуск и тесты

```bash
docker compose up -d --build backend worker      # из корня репозитория
uv run pytest backend/tests                      # юнит-тесты, без сети
uv run pytest -m integration backend/tests       # с тестовыми Postgres, S3, Redis (make test-infra-up)
```

Образ собирается из корня репозитория: `docker build -f backend/docker/Dockerfile .`. Ему нужны
`uv.lock` и `libs/contracts`.
