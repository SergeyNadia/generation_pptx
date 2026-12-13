#!/bin/sh
# Инициализация Postgres: три базы и две роли (карта уровня 1: backend → app, llm → checkpoints, llm).
#   app_user — только база app (backend, worker);  llm_user — базы checkpoints и llm (Core Engine);
#   PUBLIC — никуда.
# Официальный образ выполняет скрипт один раз, при первом запуске с пустым томом.
# Скрипт идемпотентен: повторный запуск ничего не ломает и заново применяет пароли из окружения:
#   docker compose exec postgres sh /docker-entrypoint-initdb.d/00-init.sh
# Без `set -u`: если файл не исполняемый, образ подключает его через `.` в свой shell.
set -e

: "${POSTGRES_USER:?POSTGRES_USER не задан}"
: "${APP_DB_PASSWORD:?APP_DB_PASSWORD не задан}"
: "${LLM_DB_PASSWORD:?LLM_DB_PASSWORD не задан}"

psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname postgres \
  -v app_pw="$APP_DB_PASSWORD" -v llm_pw="$LLM_DB_PASSWORD" <<'SQL'
-- роли (пароли передаются как переменные psql и экранируются через %L)
SELECT format('CREATE ROLE app_user LOGIN PASSWORD %L', :'app_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_user') \gexec
SELECT format('CREATE ROLE llm_user LOGIN PASSWORD %L', :'llm_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'llm_user') \gexec
SELECT format('ALTER ROLE app_user WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'app_pw') \gexec
SELECT format('ALTER ROLE llm_user WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'llm_pw') \gexec

-- базы: владелец базы владеет и схемой public, поэтому миграции работают без лишних GRANT
SELECT 'CREATE DATABASE app OWNER app_user'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'app') \gexec
SELECT 'CREATE DATABASE checkpoints OWNER llm_user'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'checkpoints') \gexec
-- том от прежней схемы (чекпоинты писал backend): база checkpoints переходит к llm_user
ALTER DATABASE checkpoints OWNER TO llm_user;
SELECT 'CREATE DATABASE llm OWNER llm_user'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'llm') \gexec

-- доступ: по умолчанию PUBLIC может подключаться к любой базе — отзываем
REVOKE CONNECT, TEMPORARY ON DATABASE app, checkpoints, llm, postgres FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE app TO app_user;
GRANT CONNECT, TEMPORARY ON DATABASE checkpoints, llm TO llm_user;
REVOKE CONNECT, TEMPORARY ON DATABASE checkpoints, llm FROM app_user;
REVOKE CONNECT, TEMPORARY ON DATABASE app FROM llm_user;

-- таблицы чекпойнтера, созданные прежним владельцем, — тоже llm_user (без REASSIGN OWNED:
-- он сменил бы и владельца базы app)
\connect checkpoints
SELECT format('ALTER TABLE %I.%I OWNER TO llm_user', schemaname, tablename)
  FROM pg_tables WHERE schemaname = 'public' AND tableowner = 'app_user' \gexec
SELECT format('ALTER SEQUENCE %I.%I OWNER TO llm_user', schemaname, sequencename)
  FROM pg_sequences WHERE schemaname = 'public' AND sequenceowner = 'app_user' \gexec
SQL

echo "pptxgen: базы app, checkpoints, llm и роли app_user, llm_user готовы"
