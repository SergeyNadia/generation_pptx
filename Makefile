# pptxgen — основные команды. На Windows без make: см. README, раздел «Команды без make».
SHELL := /bin/bash
COMPOSE := docker compose
PY_SRC := libs/contracts/pptxgen_contracts services/backend/app services/llm/llm_service services/mcp/mcp_service scripts/e2e_backend.py scripts/backup.py scripts/load_test.py scripts/set_env.py scripts/gen_service_keys.py examples/library_mode.py
DOCKERFILES := $(wildcard services/*/Dockerfile)

.PHONY: help env sync up down down-v ps logs stack-check persistence-check test test-infra-up test-infra-down test-integration lint fmt typecheck \
        lint-docker compose-config secrets fe-install fe-check fe-e2e eval-fake eval-stack prompts-push autofix eval-autofix-fake backup restore load-test check

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-18s %s\n", $$1, $$2}'

env: ## создать или дополнить .env: ключи JWT сервисов, пароли Redis, новые переменные
	uv run --frozen --package pptxgen-contracts python scripts/gen_service_keys.py

sync: ## установить Python-зависимости всех сервисов (uv workspace)
	uv sync --all-packages --frozen

up: ## собрать и поднять все сервисы (реплики за балансировщиками), дождаться healthy
	$(COMPOSE) up -d --build --wait --wait-timeout 600

down: ## остановить (данные в томах сохраняются)
	$(COMPOSE) down

down-v: ## остановить и удалить тома (данные пропадут)
	$(COMPOSE) down -v

ps: ## состояние сервисов
	$(COMPOSE) ps

logs: ## логи всех сервисов
	$(COMPOSE) logs -f --tail=200

stack-check: ## проверить стек: сервисы и реплики, сети, балансировщики, JWT, ACL Redis, секреты
	python scripts/check_stack.py

persistence-check: ## данные Postgres, SeaweedFS, Qdrant переживают down/up
	python scripts/check_stack.py --persistence full

test: ## юнит- и контрактные тесты (без сети и Docker)
	uv run pytest

test-integration: ## интеграционные тесты (нужны TEST_* адреса Postgres/S3/Qdrant/Redis; см. conftest.py)
	uv run pytest -m integration

test-live-search: ## эталонный набор поиска на настоящих моделях (нужны Qdrant TEST_* и модели; см. README)
	uv run pytest -m "live and integration" services/mcp/tests/integration/test_live_retriever.py -s

test-infra-up: ## тестовые Postgres, Qdrant, SeaweedFS, Redis (порты 55432, 6333, 6334, 18333, 56379)
	docker build -q -t pptxgen-test/postgres services/postgres
	docker build -q -t pptxgen-test/qdrant services/qdrant
	docker build -q -t pptxgen-test/seaweedfs services/seaweedfs
	docker run -d --rm --name pptxgen-test-pg -p 127.0.0.1:55432:5432 -e POSTGRES_USER=postgres \
	  -e POSTGRES_PASSWORD=pgsuper -e APP_DB_PASSWORD=x -e LLM_DB_PASSWORD=y pptxgen-test/postgres
	docker run -d --rm --name pptxgen-test-qdrant -p 127.0.0.1:6333:6333 -p 127.0.0.1:6334:6334 \
	  -e QDRANT__SERVICE__API_KEY=testqdrantkey pptxgen-test/qdrant
	docker run -d --rm --name pptxgen-test-s3 --hostname seaweedfs -p 127.0.0.1:18333:8333 \
	  -e S3_ACCESS_KEY=testaccess -e S3_SECRET_KEY=testsecret pptxgen-test/seaweedfs
	docker run -d --rm --name pptxgen-test-redis -p 127.0.0.1:56379:6379 redis:8.4-alpine
	@echo "дальше: eval \"\$$(python scripts/wait_test_infra.py --export)\" && make test-integration"

test-infra-down:
	docker rm -f pptxgen-test-pg pptxgen-test-qdrant pptxgen-test-s3 pptxgen-test-redis

lint: compose-config ## ruff, формат, mypy, docker compose config
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy $(PY_SRC)

fmt: ## автоисправление и форматирование
	uv run ruff check --fix .
	uv run ruff format .

typecheck:
	uv run mypy $(PY_SRC)

compose-config: ## проверка синтаксиса и подстановок docker-compose.yml
	$(COMPOSE) --env-file .env.example config -q

lint-docker: ## hadolint по всем Dockerfile
	hadolint $(DOCKERFILES)

secrets: ## gitleaks по рабочей копии
	gitleaks dir . --config .gitleaks.toml --redact --no-banner

fe-install:
	cd services/frontend && npm ci --no-audit --no-fund

fe-check: ## frontend: eslint, tsc, vitest, next build
	cd services/frontend && npm run lint && npm run typecheck && npm test && npm run build

fe-e2e: ## frontend: e2e Playwright в режиме fake (нужен next build; PW_CHROME — свой Chrome)
	cd services/frontend && npx playwright test

eval-fake: ## оценка на мини-датасете в режиме fake (проверка конвейера, без ключей)
	uv run --package pptxgen-backend python -m app.eval run --mode fake \
		--dataset eval/datasets/mini.jsonl --dataset eval/datasets/attacks.jsonl --out eval/reports/fake

eval-stack: ## оценка на стенде: кейсы + атаки, graph и agent, судья и оценки в Langfuse (ARGS=--frameworks)
	docker compose run --rm --no-deps -v ./eval:/srv/eval backend python -m app.eval run --mode stack \
		--dataset eval/datasets/cases.jsonl --dataset eval/datasets/attacks.jsonl \
		--out eval/reports/stack --push $(ARGS)

prompts-push: ## встроенные системные промпты → Langfuse (версия 1, метка production)
	docker compose run --rm --no-deps backend python -m app.eval prompts push --mode stack

autofix: ## автоисправление промпта через mcp и Langfuse: make autofix PROMPT=slide-writer.system
	docker compose run --rm --no-deps -v ./eval:/srv/eval backend python -m app.eval autofix \
		--mode stack --prompt $(PROMPT) --engines graph \
		--dataset eval/datasets/cases.jsonl --dataset eval/datasets/attacks.jsonl \
		--out eval/reports/autofix

eval-autofix-fake: ## конвейер автоисправления в режиме fake (CI, без ключей)
	uv run --package pptxgen-backend python -m app.eval autofix --mode fake --prompt slide-writer.system \
		--dataset eval/datasets/mini.jsonl --dataset eval/datasets/attacks.jsonl --out eval/reports/autofix-fake

backup: ## резервная копия стенда в backups/<время> (frontend, backend, llm ненадолго останавливаются)
	python scripts/backup.py backup

restore: ## восстановить стенд: make restore DIR=backups/<время> (данные заменяются)
	python scripts/backup.py restore $(DIR) --yes

load-test: ## нагрузка на поднятый стенд в режиме fake: make load-test ARGS="--users 10 --jobs 3"
	uv run python scripts/load_test.py --base-url http://localhost:8000 $(ARGS)

check: lint lint-docker secrets test fe-check ## все проверки этапа
