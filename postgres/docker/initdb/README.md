# initdb

Скрипты инициализации Postgres. Официальный образ выполняет их по алфавиту один раз — при
первом запуске с пустым томом `pg_data`.

`00-init.sh`:
- создаёт роли `app_user` и `llm_user` с паролями `APP_DB_PASSWORD` и `LLM_DB_PASSWORD` из
  `.env`;
- создаёт базы `app` (владелец `app_user`), `llm` и `checkpoints` (владелец `llm_user`);
- закрывает доступ к базам для `PUBLIC`.

Скрипт идемпотентный: его можно запустить ещё раз без потери данных, например чтобы применить
новые пароли из `.env`:

```bash
docker compose exec postgres sh /docker-entrypoint-initdb.d/00-init.sh
docker compose restart backend worker llm
```

Полностью пересоздать базы можно только с удалением тома: `docker compose down -v`. Все данные
при этом пропадут.
