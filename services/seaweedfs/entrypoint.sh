#!/bin/sh
# Запуск SeaweedFS с S3 API. Проверено на weed 4.56:
#   /healthz на порту S3 отвечает 200 без подписи; анонимный доступ к бакетам — 403.
set -eu

: "${S3_ACCESS_KEY:?S3_ACCESS_KEY не задан}"
: "${S3_SECRET_KEY:?S3_SECRET_KEY не задан}"

case "${S3_ACCESS_KEY}${S3_SECRET_KEY}" in
  *'"'* | *'\'* | *' '*)
    echo "S3_ACCESS_KEY и S3_SECRET_KEY не должны содержать кавычки, обратную косую черту и пробелы" >&2
    exit 1
    ;;
esac

CONFIG_DIR="${S3_CONFIG_DIR:-/tmp/pptxgen}"
mkdir -p "$CONFIG_DIR"
umask 077
cat > "$CONFIG_DIR/s3.json" <<EOF
{
  "identities": [
    {
      "name": "pptxgen",
      "credentials": [{"accessKey": "${S3_ACCESS_KEY}", "secretKey": "${S3_SECRET_KEY}"}],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    }
  ]
}
EOF

# -ip задаёт имя узла внутри кластера, -ip.bind=0.0.0.0 — слушать во всех сетях контейнера
# (seaweedfs стоит в двух сетях: front для браузера и storage для backend и mcp).
exec weed -logtostderr=true server \
  -dir=/data \
  -ip=seaweedfs \
  -ip.bind=0.0.0.0 \
  -master.volumeSizeLimitMB=1024 \
  -volume.max=0 \
  -s3 \
  -s3.port=8333 \
  -s3.config="$CONFIG_DIR/s3.json"
