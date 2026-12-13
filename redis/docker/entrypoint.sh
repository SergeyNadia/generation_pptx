#!/bin/sh
# Запуск Redis с ACL на каждый сервис (очередь и кэш).
#   backend — q:* (очередь задач), rl:* (общий лимит попыток входа);
#   worker  — q:* (очередь задач);
#   mcp     — mcp:* (решения о доступе от backend, кэш поиска);
#   models  — models:* (кэш эмбеддингов).
# Опасные команды (FLUSHALL, KEYS, CONFIG, DEBUG …) не разрешены никому.
set -eu

for name in REDIS_BACKEND_PASSWORD REDIS_WORKER_PASSWORD REDIS_MCP_PASSWORD REDIS_MODELS_PASSWORD; do
  eval "value=\${$name:-}"
  if [ -z "$value" ]; then
    echo "$name не задан" >&2
    exit 1
  fi
  case "$value" in
    *' '* | *'"'* | *"'"* | *'\'* | *'>'* | *'<'*)
      echo "$name: без пробелов, кавычек, обратной косой черты и знаков < >" >&2
      exit 1
      ;;
  esac
done

CONFIG_DIR="${REDIS_CONFIG_DIR:-/tmp/pptxgen}"
mkdir -p "$CONFIG_DIR"
umask 077
cat > "$CONFIG_DIR/users.acl" <<ACL
user default off
user backend on >${REDIS_BACKEND_PASSWORD} ~q:* ~rl:* resetchannels +@all -@dangerous -@admin
user worker on >${REDIS_WORKER_PASSWORD} ~q:* resetchannels +@all -@dangerous -@admin
user mcp on >${REDIS_MCP_PASSWORD} ~mcp:* resetchannels +@all -@dangerous -@admin
user models on >${REDIS_MODELS_PASSWORD} ~models:* resetchannels +@all -@dangerous -@admin
ACL

# Очередь (q:*) — без срока жизни и не вытесняется (volatile-lru трогает только ключи с TTL);
# кэш — с TTL и вытесняется первым при нехватке памяти. AOF: очередь переживает перезапуск.
exec redis-server \
  --aclfile "$CONFIG_DIR/users.acl" \
  --appendonly yes \
  --appendfsync everysec \
  --dir /data \
  --maxmemory "${REDIS_MAXMEMORY:-512mb}" \
  --maxmemory-policy volatile-lru \
  --protected-mode no
