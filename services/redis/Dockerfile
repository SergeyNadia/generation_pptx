# syntax=docker/dockerfile:1
# Redis (замечание преподавателя, п. 5): очередь задач (Redis Streams) и кэш.
# У каждого сервиса свой пользователь ACL и свой префикс ключей; пользователь default выключен.
# Пароли приходят из окружения; файл ACL собирается при старте и в образ не попадает.
# [Проверить] тег образа redis:8.4-alpine в вашем реестре (или зеркале).
FROM redis:8.4-alpine
COPY entrypoint.sh /usr/local/bin/pptxgen-redis.sh
EXPOSE 6379
ENTRYPOINT ["/bin/sh", "/usr/local/bin/pptxgen-redis.sh"]
