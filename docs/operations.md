# Эксплуатация

Раздел 10.2 контекста: один сервер, `docker compose`, миграции выполняют сами сервисы при
старте (backend — базы `app` и `checkpoints`, llm — `llm`).

## Состояние

```bash
docker compose ps                     # семь healthy
python scripts/check_stack.py         # сервисы, сети по матрице доступа, секреты
curl -s localhost:8000/health         # backend: postgres, s3, llm
docker compose logs -f backend llm    # логи
```

`/health` у llm показывает роли моделей (`role:<имя>`: ok или причина) и векторы.
Трейсы и расход — в Langfuse (по `run_id`), сводка расхода — `GET /v1/usage` у llm.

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

- Во время копии frontend, backend и llm остановлены (обычно меньше минуты): три
  хранилища согласованы между собой. Остальные сервисы работают.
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
`JOB_WORKERS` задаёт число одновременных задач на процесс backend.

## Частые проблемы

| Симптом | Причина и что делать |
|---|---|
| backend не стартует: «слабые секреты в prod» | замените `change-me` и короткие значения в `.env` |
| `/health` llm: `role:judge: fail: …семейство…` | судья той же модели, что генератор — выберите другую `JUDGE_MODEL` |
| задачи `budget_exceeded` | поднять `BUDGET_USD` (не выше `MAX_BUDGET_USD` у llm) или упростить запрос |
| превью не строятся (замечание в версии) | логи mcp: LibreOffice, память контейнера (`mem_limit`) |
| вход — 429 | 10 неудачных попыток на логин за 5 минут; подождать `Retry-After` |
