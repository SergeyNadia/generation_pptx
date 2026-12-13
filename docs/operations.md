# Эксплуатация

Раздел 10.2 контекста: один сервер, `docker compose`, миграции выполняют сами сервисы при
старте (backend — база `app`, llm — базы `llm` и `checkpoints`); реплики стартуют одновременно,
поэтому миграции идут под advisory-блокировкой Postgres.

## Состояние

```bash
docker compose ps                     # четырнадцать сервисов, все реплики healthy
python scripts/check_stack.py         # реплики, балансировщики, JWT, сети, секреты, ACL Redis
curl -si localhost:8000/health        # backend: postgres, s3, redis; X-Upstream — реплика
docker compose logs -f backend worker llm models mcp
```

`/health` у models (изнутри сети) показывает роли моделей (`role:<имя>`: ok или причина),
состояние деплойментов пулов и векторы; у llm — базы `llm` и `checkpoints` и свободные слоты
задач; у mcp — Qdrant, ClamAV, Redis. Трейсы, оценки, промпты и датасеты — в Langfuse
(по `run_id`), расход запуска — таблица `usage_log` базы `llm`, итог приходит в задачу backend.

Очередь задач:

```bash
docker compose exec redis redis-cli --user backend --pass "$REDIS_BACKEND_PASSWORD" XLEN q:jobs
docker compose exec redis redis-cli --user backend --pass "$REDIS_BACKEND_PASSWORD" XPENDING q:jobs workers
docker compose exec redis redis-cli --user backend --pass "$REDIS_BACKEND_PASSWORD" XRANGE q:jobs:dead - +
```

Задача, которую worker взял и не подтвердил за `JOB_VISIBILITY_S` (упал контейнер),
забирается другим worker; после `JOB_MAX_DELIVERIES` попыток она уходит в `q:jobs:dead`,
а задача помечается ошибкой. Продолжение графа после сбоя — с чекпоинта в базе `checkpoints`
(llm, thread_id = id задачи): повторная доставка даёт те же id презентации и версии.

## Резервные копии

```bash
python scripts/backup.py backup                         # → backups/<время>/
python scripts/backup.py verify backups/<время>         # контрольные суммы
python scripts/backup.py restore backups/<время> --yes  # заменяет все данные стенда
python scripts/check_stack.py
```

| Что | Как | Файл |
|---|---|---|
| Postgres `app`, `checkpoints`, `llm` | `pg_dump -Fc` в контейнере postgres | `postgres-<база>.dump` |
| Qdrant `chunks` | снимок через mcp (`python -m mcp_service.snapshots`) — ключ Qdrant знает только mcp | `qdrant.snapshot` |
| SeaweedFS | tar тома `/data` | `seaweedfs.tar` |

- Во время копии frontend, backend, worker и llm остановлены (обычно меньше минуты): три
  хранилища согласованы между собой. Остальные сервисы работают. Redis не копируется: в нём
  очередь (незавершённые задачи после восстановления помечаются ошибкой), лимиты и кэши.
- `manifest.json` хранит размеры и SHA-256; `restore` сначала проверяет их и ничего не
  трогает, если копия повреждена.
- Копия содержит данные пользователей (персональные данные): храните её как рабочую базу,
  вне репозитория (`backups/` в `.gitignore`). Секретов в копии нет — `.env` храните отдельно.
- Qdrant можно восстановить и переиндексацией из `chunks`, но это платные dense-эмбеддинги —
  поэтому снимок.
- [Допущение] Расписание — на усмотрение хозяина (например, cron раз в сутки и хранение
  7 копий). Проверка восстановления — в CI (задание `stack`) на каждом PR.

Ограничение: `pg_restore --clean` удаляет и пересоздаёт объекты из копии; таблицы, которых
в копии нет (например, после новой миграции), остаются. Восстанавливайте копию на ту же
версию pptxgen, с которой она сделана (`created` в `manifest.json`, тег образа в `.env`).

## Обновление и откат

```bash
# обновление на новый релиз
python scripts/backup.py backup
# в .env: IMAGE_TAG=v0.2.0
docker compose pull && docker compose up -d --wait
python scripts/check_stack.py

# откат: прежний тег и, если миграции несовместимы, копия
# в .env: IMAGE_TAG=v0.1.0
python scripts/backup.py restore backups/<время до обновления> --yes
docker compose up -d --wait
```

Миграции Alembic обратимы (тест up → down → up), но откат образов с более старой схемой
надёжнее делать вместе с копией данных, сделанной до обновления.

## Нагрузка

```bash
python scripts/load_test.py --base-url http://localhost:8000 --users 10 --jobs 3     # нагрузка
python scripts/load_test.py --base-url http://localhost:8000 --users 4 --duration 1800  # долгий
```

Только в режиме `LLM_PROVIDER_MODE=fake` — на настоящих моделях каждая задача тратит бюджет.
Сводка: время ответа по эндпоинтам (p50/p95), задачи в минуту, ошибки, деградация к концу
долгого прогона; код выхода 1 при превышении порогов.

Ориентиры (песочница, backend в одном процессе, `JOB_WORKERS=2`, модели fake, 20
пользователей × 3 задачи): 60 из 60 задач, 0 ошибок, ~265 задач/мин, p95 опроса 0,04 с,
p95 `register`/`login` ~1,9 с — argon2id намеренно медленный, это предел по входам в
секунду, а не утечка. Узкое место на настоящих моделях — время ответа провайдера:
`JOB_WORKERS` × `WORKER_REPLICAS` и `LLM_JOB_WORKERS` × `LLM_REPLICAS` — число одновременных
задач, `MODELS_REPLICAS` и деплойменты ролей — пропускная способность моделей. Кэши: векторы
в models (Redis, `EMBED_CACHE_TTL_S`), результаты поиска и решения о доступе в mcp
(поиск сбрасывается при переиндексации задачи).

## Частые проблемы

| Симптом | Причина и что делать |
|---|---|
| backend не стартует: «слабые секреты в prod» | замените `change-me` и короткие значения в `.env` |
| `/health` models: `role:judge: fail: …семейство…` | судья той же модели, что генератор — выберите другую `JUDGE_MODEL` |
| задачи `budget_exceeded` | поднять `BUDGET_USD` (не выше `MAX_BUDGET_USD` у llm) или упростить запрос |
| превью не строятся (замечание в версии) | логи mcp: LibreOffice, память контейнера (`mem_limit`) |
| вход — 429 | 10 неудачных попыток на логин за 5 минут; подождать `Retry-After` |
| `POST /jobs` — 503 | очередь заполнена (`QUEUE_MAX_LENGTH`): добавить `WORKER_REPLICAS` |
| инструменты — `forbidden: …` | mcp получил отказ от backend: задача завершена, чужой ключ или run_id, действие не нужно сценарию; при `backend unreachable` — проверить backend и `MCP_JWT_PUBLIC_KEY` |
| задачи ждут, в логах worker `busy` | все слоты llm заняты: добавить `LLM_REPLICAS` или `LLM_JOB_WORKERS` |
| 401 между сервисами | ключи JWT не совпадают: `make env`, затем `docker compose up -d` |
| `provider_unavailable` | все деплойменты роли на паузе после 429/5xx — `/health` models, ключи и лимиты провайдера |
| llm: `permission denied for database checkpoints` | том Postgres создан до переноса чекпоинтов в llm: `docker compose exec postgres sh /docker-entrypoint-initdb.d/00-init.sh` |
