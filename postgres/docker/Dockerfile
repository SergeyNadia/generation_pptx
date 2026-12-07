# syntax=docker/dockerfile:1
# Один сервис Postgres, три базы: app, checkpoints, llm (раздел 2.4, п. 2).
# Скрипты из initdb/ выполняются один раз — при первом запуске с пустым томом.
FROM postgres:17-alpine
COPY initdb/ /docker-entrypoint-initdb.d/
