# Внедрение pptxgen: режимы A, B, C

Раздел 10.3 контекста. Во всех режимах выход — `.pptx` и PNG-превью; ключи провайдеров
моделей знает только сервис llm (в режиме C — ваш ModelClient).

| Режим | Что получает проект | Когда выбирать |
|---|---|---|
| **A** | Отдельное приложение: UI, API, ядро и хранилища в одном Compose | Нужен готовый сервис «как есть» |
| **B** (рекомендуется) | REST API рядом с вашим проектом: ключ сервиса + `owner_id` ваших пользователей | Своё приложение, свой UI и свои пользователи |
| **C** | Библиотека: ядро `app.core` с вашими адаптерами четырёх портов | Нет отдельных контейнеров, всё в процессе вашего Python-сервиса |

## Перед любым режимом: `.env`

```powershell
Copy-Item .env.example .env
```

Обязательно замените все `change-me` (prod с ними не стартует): `JWT_SECRET` (≥ 32 символа),
`LLM_SERVICE_TOKEN`, `MCP_SERVICE_TOKEN`, `QDRANT_API_KEY`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`,
пароли Postgres. Сгенерировать: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

Для настоящих моделей: `LLM_PROVIDER_MODE=real`, `OPENROUTER_API_KEY`, модели ролей
`ORCHESTRATOR_MODEL`, `SLIDE_WRITER_MODEL`, `EMBEDDINGS_MODEL` (размерность = `DENSE_DIM`),
`JUDGE_MODEL` (другого семейства). Трейсы — `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`.

Для prod: `ENV=prod` (слабые секреты — отказ старта), `COOKIE_SECURE=1`,
`AUTH_REGISTRATION=false` (пользователей заводит администратор), HTTPS через reverse proxy
перед frontend (3000) и S3 (8333), `S3_PUBLIC_ENDPOINT` — внешний https-адрес S3.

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

1. Поднимите стек как в режиме A (frontend можно не открывать наружу).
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
curl -s  "${H[@]}" $API/versions/<version_id>/download   # подписанная ссылка на .pptx
curl -s  "${H[@]}" $API/versions/<version_id>/previews   # подписанные ссылки на PNG
```

Файлы — полем `files` (до 10 × 20 МБ); правка — `POST /presentations/{id}/edit`;
откат — `POST /presentations/{id}/rollback`; ответ на уточняющий вопрос роутера —
`POST /jobs/{id}/reply`. Полная схема — http://localhost:8000/docs.

Ключ сервиса храните только на своём сервере: в браузер его отдавать нельзя (frontend
pptxgen его и не пропускает — заголовки фильтруются BFF).

## Режим C · библиотека

Ядро — пакет `pptxgen-backend` (`app.core`) и контракты `pptxgen-contracts`. Нужны
реализации четырёх портов (`app/core/ports.py`):

| Порт | Встроенные реализации | Ваш вариант |
|---|---|---|
| `Repository` | `SqlRepository` (Postgres), `MemoryRepository` | своя БД; корректность — контрактные тесты `services/backend/tests/contracts` |
| `FileStore` | `S3FileStore`, `MemoryFileStore` | своё хранилище; ключи строит ядро (`app/core/keys.py`) |
| `ModelClient` | `HttpModelClient` (к сервису llm), `FakeModelClient` | обычно `HttpModelClient`: ключи остаются в llm, бюджет и учёт — там же |
| `RunContext` | — | создаётся ядром на задачу (owner_id, run_id, бюджет) |

Рабочий пример без сети и ключей — [examples/library_mode.py](../examples/library_mode.py)
(проверяется тестом `tests/ops/test_modes.py`):

```bash
uv run --package pptxgen-backend python examples/library_mode.py out.pptx
```

Ограничения режима C: PNG-превью, антивирус и разбор документов делает mcp — без сервисов
llm и mcp доступны генерация и правка `.pptx` по тексту; сценарий 3 и превью требуют их.
