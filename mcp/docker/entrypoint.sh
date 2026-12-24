#!/bin/sh
# Запуск mcp: clamd в фоне (если есть базы сигнатур), затем MCP-сервер.
# Без баз scan_file отказывает (fail closed), а /health показывает clamd: fail.
# Для разработки без доступа к базам ClamAV: ANTIVIRUS_MODE=signature (только EICAR).
set -e

mkdir -p /tmp/clamav

# Хватает файла любого вида: сразу после загрузки freshclam кладёт только *.cvd, а *.cld
# появляются после обновлений. `ls *.cvd *.cld` давал ошибку, если нет хотя бы одного вида.
has_signatures() {
  for file in "${CLAMAV_DB_DIR:-/var/lib/clamav}"/*.cvd "${CLAMAV_DB_DIR:-/var/lib/clamav}"/*.cld; do
    if [ -s "$file" ]; then return 0; fi
  done
  return 1
}

if [ "${ANTIVIRUS_MODE:-clamav}" = "clamav" ]; then
  if has_signatures; then
    clamd -c /etc/clamav/clamd.conf
  else
    echo "ClamAV: нет баз сигнатур в образе — scan_file будет отказывать." >&2
    echo "Пересоберите образ с доступом к базам (CLAMAV_MIRROR) или задайте ANTIVIRUS_MODE=signature." >&2
  fi
fi

exec uvicorn mcp_service.server:app --host 0.0.0.0 --port 8100 --no-server-header
