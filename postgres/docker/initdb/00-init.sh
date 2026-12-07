#!/bin/sh
# Инициализация Postgres: три базы и две роли (раздел 2.4, п. 2; раздел 3.6).
#   app_user — базы app и checkpoints;  llm_user — только база llm;  PUBLIC — никуда.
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
SELECT 'CREATE DATABASE checkpoints OWNER app_user'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'checkpoints') \gexec
SELECT 'CREATE DATABASE llm OWNER llm_user'
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'llm') \gexec

-- доступ: по умолчанию PUBLIC может подключаться к любой базе — отзываем
REVOKE CONNECT, TEMPORARY ON DATABASE app, checkpoints, llm, postgres FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE app, checkpoints TO app_user;
GRANT CONNECT, TEMPORARY ON DATABASE llm TO llm_user;
REVOKE CONNECT ON DATABASE llm FROM app_user;
REVOKE CONNECT ON DATABASE app, checkpoints FROM llm_user;
SQL

echo "pptxgen: базы app, checkpoints, llm и роли app_user, llm_user готовы"
