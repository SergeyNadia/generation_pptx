# Внедрение pptxgen: режимы A, B, C

Раздел 10.3 контекста. Во всех режимах выход — `.pptx` и PNG-превью; ключи провайдеров
моделей знает только сервис models. backend запускает задачу в llm (Core Engine), llm
вызывает models (модели и векторы) и mcp (инструменты); mcp спрашивает у backend, разрешено ли
действие. models и mcp принимают только llm.

| Режим | Что получает проект | Когда выбирать |
|---|---|---|
| **A** | Отдельное приложение: UI, API, ядро и хранилища в одном Compose | Нужен готовый сервис «как есть» |
| **B** (рекомендуется) | REST API рядом с вашим проектом: ключ сервиса + `owner_id` ваших пользователей | Своё приложение, свой UI и свои пользователи |
| **C** | Библиотека: `app.core` backend с вашими адаптерами портов; задачи — в сервис llm | Свой Python-сервис вместо backend pptxgen |

## Перед любым режимом: `.env`

```bash
uv run --package pptxgen-contracts python scripts/gen_service_keys.py   # или make env
```

Скрипт создаёт `.env` из `.env.example`: случайные значения вместо всех `change-me`
(`JWT_SECRET`, `QDRANT_API_KEY`, `S3_*`, пароли Postgres и Redis) и пары ключей Ed25519 для
JWT между сервисами — `BACKEND_JWT_PRIVATE_KEY`, `WORKER_JWT_PRIVATE_KEY`,
`LLM_JWT_PRIVATE_KEY`, `MCP_JWT_PRIVATE_KEY` и их открытые ключи `*_JWT_PUBLIC_KEY`. Если
`.env` уже есть, скрипт дописывает недостающее, переносит значения переименованных переменных
и комментирует устаревшие; ваши значения не трогает. Закрытый ключ получает только его
сервис, открытые — те, кто проверяет подпись:

| Кто вызывает | Кого | Ключ подписи | Кто проверяет |
|---|---|---|---|
| backend, worker | llm (`/v1/jobs`, `/v1/tools/scan_file`) | `BACKEND_/WORKER_JWT_PRIVATE_KEY` | llm по `BACKEND_/WORKER_JWT_PUBLIC_KEY` |
| llm | models (`/v1`) | `LLM_JWT_PRIVATE_KEY` | models по `LLM_JWT_PUBLIC_KEY` |
| llm | mcp (`/mcp`) | `LLM_JWT_PRIVATE_KEY` | mcp по `LLM_JWT_PUBLIC_KEY` |
| mcp | backend (`/internal/authz/check`) | `MCP_JWT_PRIVATE_KEY` | backend по `MCP_JWT_PUBLIC_KEY` |

В токене llm → models — остаток бюджета запуска: llm считает его по своей базе (`usage_log`),
models отказывает, если остаток не больше нуля.

Смена ключа: удалите строки пары из `.env`, запустите скрипт ещё раз и
`docker compose up -d` (токены живут 60 с, старые перестают приниматься сразу).

Для настоящих моделей: `LLM_PROVIDER_MODE=real`, `OPENROUTER_API_KEY`, модели ролей
`ORCHESTRATOR_MODEL`, `SLIDE_WRITER_MODEL`, `EMBEDDINGS_MODEL` (размерность = `DENSE_DIM`),
`JUDGE_MODEL` (другого семейства). Трейсы — `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`.

Несколько деплойментов одной роли (несколько моделей или ключей) — списки через запятую в
`<РОЛЬ>_MODEL`, `<РОЛЬ>_BASE_URL`, `<РОЛЬ>_API_KEY` и доли `<РОЛЬ>_WEIGHTS`: models распределяет
запросы по наименее занятому, при 429/5xx/таймауте ставит деплоймент на паузу
(`DEPLOYMENT_COOLDOWN_S`) и повторяет на следующем.

Для prod: `ENV=prod` (слабые секреты — отказ старта), `COOKIE_SECURE=1`,
`AUTH_REGISTRATION=false` (пользователей заводит администратор), HTTPS через reverse proxy
перед api-lb/frontend. S3 наружу не публикуется: `.pptx` и PNG отдаёт backend
(`/versions/{id}/file`, `/versions/{id}/previews/{n}`).

Масштаб: `BACKEND_REPLICAS`, `WORKER_REPLICAS`, `LLM_REPLICAS`, `MODELS_REPLICAS`,
`MCP_REPLICAS` в `.env`. Балансировщики (api-lb, llm-lb, models-lb, mcp-lb) находят реплики
через DNS Docker (`resolve`), так что `docker compose up -d --scale models=4` не требует правки
конфигов. Очередь задач — Redis Streams (`QUEUE_MAX_LENGTH`, `JOB_VISIBILITY_S`,
`JOB_MAX_DELIVERIES`); одновременных задач — `JOB_WORKERS` на реплику worker и
`LLM_JOB_WORKERS` на реплику llm. Все слоты llm заняты — llm отвечает 503 `busy`, worker
возвращает задачу в очередь; повтор той же задачи продолжает граф с чекпоинта.

## Режим A · отдельное приложение

Сборка у себя:

```bash
docker compose up -d --build --wait --wait-timeout 900
python scripts/check_stack.py
```

Готовые образы релиза (GitHub Container Registry, задание `release`):

```bash
# в .env
IMAGE_REGISTRY=ghcr.io/<владелец>/pptxgen
IMAGE_TAG=v0.1.0
# затем
docker compose pull
docker compose up -d --wait
```

Пользователи регистрируются в интерфейсе http://localhost:3000 (или их заводит
администратор при `AUTH_REGISTRATION=false`).

## Режим B · сервис рядом с проектом (REST)

1. Поднимите стек как в режиме A (frontend можно не открывать наружу; API — порт api-lb 8000).
2. Задайте `SERVICE_ACCESS_KEY` (≥ 32 случайных символа) в `.env` и перезапустите backend.
3. Ваш сервер ходит в API backend с двумя заголовками:

```http
X-Api-Key: <SERVICE_ACCESS_KEY>
X-Owner-Id: <id вашего пользователя, [A-Za-z0-9_-], до 56 символов>
```

Внутри pptxgen владелец становится `svc-<id>`: данные разных ваших пользователей разделены
так же, как у зарегистрированных, и не пересекаются с ними. Неверный ключ — 401, перебор
ключа — 429 (лимит `LOGIN_MAX_ATTEMPTS` за `LOGIN_WINDOW_S` с одного адреса).

Типовой поток (сценарий 1):

```bash
API=http://localhost:8000
H=(-H "X-Api-Key: $SERVICE_ACCESS_KEY" -H "X-Owner-Id: user-42")

job=$(curl -s "${H[@]}" -F "text=Презентация на 5 слайдов про онбординг" $API/jobs)
id=$(echo "$job" | jq -r .id)
curl -sN "${H[@]}" $API/jobs/$id/events            # SSE-статусы до end
curl -s  "${H[@]}" $API/jobs/$id                   # presentation_id
curl -s  "${H[@]}" $API/presentations/<presentation_id>
curl -s  "${H[@]}" $API/versions/<version_id>/download   # {"url": "/versions/<id>/file"}
curl -s  "${H[@]}" -o deck.pptx $API/versions/<version_id>/file
curl -s  "${H[@]}" $API/versions/<version_id>/previews   # {"urls": ["/versions/<id>/previews/1", …]}
```

Файлы — полем `files` (до 10 × 20 МБ); правка — `POST /presentations/{id}/edit`;
откат — `POST /presentations/{id}/rollback`; ответ на уточняющий вопрос роутера —
`POST /jobs/{id}/reply`. Полная схема — http://localhost:8000/docs. Ответ 503 с `Retry-After` на `POST /jobs` —
очередь заполнена, повторите позже.

Ключ сервиса храните только на своём сервере: в браузер его отдавать нельзя (frontend
pptxgen его и не пропускает — заголовки фильтруются BFF).

## Режим C · библиотека

Пакет `pptxgen-backend` (`app.core`: Security Gate, роутер, запуск задач и запись итога) и
контракты `pptxgen-contracts`. Нужны реализации портов (`app/core/ports.py`):

| Порт | Встроенные реализации | Ваш вариант |
|---|---|---|
| `Repository` | `SqlRepository` (Postgres), `MemoryRepository` | своя БД; корректность — контрактные тесты `backend/tests/contracts` |
| `FileStore` | `S3FileStore`, `MemoryFileStore` | своё хранилище; ключи строит ядро (`app/core/keys.py`) |
| `LlmClient` | `HttpLlmClient` (к сервису llm по JWT, поток событий задачи), `FakeLlmClient` | обычно `HttpLlmClient`: Core Engine, модели, инструменты, бюджет и учёт остаются в llm, models и mcp |
| `RunContext` | — | создаётся на задачу (owner_id, run_id, job_id, бюджет) |

Рабочий пример без сети и ключей — [examples/library_mode.py](../examples/library_mode.py)
(проверяется тестом `tests/ops/test_modes.py`):

```bash
uv run --package pptxgen-backend python examples/library_mode.py out.pptx
```

Ограничения режима C: генерацию, правку, превью, антивирус, разбор документов и поиск делают
сервисы llm, models и mcp — без них работают только Security Gate, роутер и хранение
(`FakeLlmClient` отдаёт заготовку `.pptx`). mcp спрашивает у backend, разрешено ли действие
(`/internal/authz/check`), поэтому ваш сервис должен отвечать на этот запрос — роутер
`app.api` подключается как есть, или свой ответ с тем же контрактом
(`pptxgen_contracts.gateway_api.AuthzRequest` → `AuthzDecision`).
