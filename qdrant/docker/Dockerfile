# syntax=docker/dockerfile:1
# Qdrant доступен только из mcp (сеть vectors). API-ключ приходит из окружения:
# QDRANT__SERVICE__API_KEY. /healthz отвечает без ключа, остальное API — только с ключом.
FROM qdrant/qdrant:v1.20.3
COPY config.yaml /qdrant/config/local.yaml
