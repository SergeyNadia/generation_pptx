# scripts

Служебные скрипты. Запускаются из корня репозитория.

| Скрипт | Что делает | Запуск |
|---|---|---|
| `gen_service_keys.py` | создаёт `.env` из `.env.example`: ключи Ed25519 для JWT между сервисами, случайные пароли; на готовом `.env` только дописывает недостающее | `make env` или `uv run --package pptxgen-contracts python scripts/gen_service_keys.py` |
| `check_stack.py` | проверка поднятого стека: все реплики `healthy`, матрица сетей, балансировщики, JWT, ACL Redis, чужие секреты в контейнерах; `--persistence full` — данные переживают перезапуск | `python scripts/check_stack.py` |
| `wait_test_infra.py` | ждёт тестовые Postgres, Qdrant, SeaweedFS и Redis и печатает переменные `TEST_*` | `eval "$(python scripts/wait_test_infra.py --export)"` |
| `backup.py` | резервная копия и восстановление: базы Postgres, бакет SeaweedFS, снимок Qdrant | `make backup`, `make restore DIR=backups/<время>` |
| `load_test.py` | нагрузочный и долгий тест backend в режиме fake | `make load-test ARGS="--users 10 --jobs 3"` |
| `langfuse_dump.py` | выгрузка последних запусков из Langfuse (Observations API v2) в `out/langfuse_dump.json`; ключи берёт из `.env` и не выводит | `uv run python scripts/langfuse_dump.py --traces 3 --steps ""` |
| `set_env.py` | подставляет значения в `.env` в CI (секреты из GitHub Secrets, без вывода в лог) | используется в workflow |
| `e2e_backend.py` | backend в режиме fake для e2e-тестов frontend (Playwright) | `make fe-e2e` |

На Docker Desktop (Windows, macOS) `check_stack.py` показывает выход в интернет у frontend и
backend как предупреждение, а не ошибку: Docker Desktop не выполняет
`enable_ip_masquerade: false`. На Linux это ошибка.
