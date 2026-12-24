# tests

Тесты, которые затрагивают несколько сервисов сразу. Тесты отдельного сервиса лежат в его
папке: `backend/tests`, `llm/tests`, `models/tests`, `mcp/tests`, `libs/contracts/tests`,
`frontend/tests`.

| Папка | Что проверяет | Что нужно |
|---|---|---|
| `config/` | политика `compose.yaml` (сети, порты, секреты, реплики), согласованность `check_stack.py` с compose, гигиена репозитория (`.env.example`, закреплённые образы, LF в shell-скриптах), версии релиза, зависимости Docling | ничего |
| `inprocess/` | цепочки сервисов в одном процессе (`stack.py`): backend → llm → models и mcp → backend authz, включая Deep Agent и общий бюджет | ничего; поиск — с `TEST_QDRANT_*` |
| `integration/` | те же цепочки на настоящих Postgres, S3, Qdrant и Docling, три сценария целиком | `make test-infra-up` и `TEST_*`; `TEST_DOCLING_PYTHON` |
| `ops/` | резервное копирование, генерация ключей, нагрузочный скрипт, режимы внедрения, `set_env.py` | для `pg_dump` — тестовый Postgres и клиент PostgreSQL в PATH |

```bash
uv run pytest                                   # всё, что не требует инфраструктуры
make test-infra-up
eval "$(python scripts/wait_test_infra.py --export)"
uv run pytest                                   # плюс интеграционные
make test-infra-down
```

Метки pytest: `integration`, `security`, `stack`, `live`. Тесты с `live` по умолчанию не
запускаются: им нужны настоящие модели.

Если тест пропущен, в причине сказано, чего не хватает: «нет переменных окружения TEST_…»,
«нужен psql в PATH», «нет LibreOffice», «только Linux» и т. п. На Windows тесты с пометкой
«только Linux» пропускаются всегда — запускай их в WSL или в CI.
