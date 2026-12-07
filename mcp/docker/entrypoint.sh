#!/bin/sh
# Запуск mcp: clamd в фоне (если есть базы сигнатур), затем MCP-сервер.
# Без баз scan_file отказывает (fail closed), а /health показывает clamd: fail.
# Для разработки без доступа к базам ClamAV: ANTIVIRUS_MODE=signature (только EICAR).
set -e

mkdir -p /tmp/clamav

if [ "${ANTIVIRUS_MODE:-clamav}" = "clamav" ]; then
  if ls /var/lib/clamav/*.cvd /var/lib/clamav/*.cld >/dev/null 2>&1; then
    clamd -c /etc/clamav/clamd.conf
  else
    echo "ClamAV: нет баз сигнатур в образе — scan_file будет отказывать." >&2
    echo "Пересоберите образ с доступом к базам (CLAMAV_MIRROR) или задайте ANTIVIRUS_MODE=signature." >&2
  fi
fi

exec uvicorn mcp_service.server:app --host 0.0.0.0 --port 8100 --no-server-header
