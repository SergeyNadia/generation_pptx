# redis

Redis 8.4 (`docker/Dockerfile`, запуск — `docker/entrypoint.sh`, данные — том `redis_data`).
Хранит очередь задач и кэши. У каждого сервиса свой пользователь ACL с доступом только к своим
ключам:

| Пользователь | Ключи | Для чего |
|---|---|---|
| `backend` | `q:*`, `rl:*` | постановка задач в очередь, лимит попыток входа |
| `worker` | `q:*` | чтение очереди (Redis Streams) |
| `mcp` | `mcp:*` | кэш решений backend о доступе и кэш поиска |
| `models` | `models:*` | кэш эмбеддингов |

Пользователь `default` выключен. Опасные команды (`FLUSHALL`, `KEYS`, `CONFIG`, `DEBUG` и др.)
запрещены всем.

Пароли — `REDIS_BACKEND_PASSWORD`, `REDIS_WORKER_PASSWORD`, `REDIS_MCP_PASSWORD`,
`REDIS_MODELS_PASSWORD`; лимит памяти — `REDIS_MAXMEMORY`. Пароли пишутся без пробелов,
кавычек и знаков `< >`: иначе entrypoint откажется запускаться. После смены паролей в `.env`
контейнер нужно пересоздать: `docker compose up -d --force-recreate redis`.

Наружу порт не открыт. Сети: `queue` (backend, worker), `cache` (mcp), `models-cache` (models).
