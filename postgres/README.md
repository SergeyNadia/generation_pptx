# postgres

Один сервис PostgreSQL 17 с тремя базами и двумя ролями (образ — `docker/Dockerfile`, данные —
том `pg_data`):

| База | Владелец | Кто пользуется | Что хранит |
|---|---|---|---|
| `app` | `app_user` | backend, worker | пользователи, задачи, документы, презентации, версии, источники слайдов |
| `llm` | `llm_user` | llm | `usage_log`: расход токенов и денег по каждому вызову |
| `checkpoints` | `llm_user` | llm | чекпоинты LangGraph (продолжение задачи с места сбоя) |

Роли не видят чужие базы, у `PUBLIC` прав нет. Базы и роли создаёт
`docker/initdb/00-init.sh` — подробнее в [docker/initdb/README.md](docker/initdb/README.md).

Наружу порт не открыт. Сеть `data` видят backend и worker, сеть `llmdata` — llm.

```bash
docker compose exec postgres psql -U postgres -d app    # консоль (суперпользователь из .env)
make backup                                            # pg_dump всех баз в backups/<время>
```
