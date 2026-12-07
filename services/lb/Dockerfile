# syntax=docker/dockerfile:1
# Балансировщик нагрузки (замечание преподавателя, п. 5–6): один образ nginx для api-lb
# (frontend → реплики backend), mcp-lb (backend/worker → реплики mcp) и llm-lb (mcp → реплики
# llm). Конфигурация — шаблон, значения приходят из окружения сервиса в compose.
# [Проверить] nginx ≥ 1.27.3: параметр resolve в upstream (перечитывание реплик из DNS Docker).
FROM nginx:1.29-alpine
COPY default.conf.template /etc/nginx/templates/default.conf.template
ENV LB_LISTEN=8000 \
    LB_UPSTREAM_HOST=backend \
    LB_UPSTREAM_PORT=8000 \
    LB_MAX_BODY=16m \
    LB_READ_TIMEOUT=600s \
    LB_DENY_PREFIX=/__none__/
EXPOSE 8000
