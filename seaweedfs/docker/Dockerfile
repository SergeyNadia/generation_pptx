# syntax=docker/dockerfile:1
# SeaweedFS одним контейнером (MVP): master + volume + filer + S3 API на порту 8333.
# Ключи S3 приходят из окружения; файл identities собирается при старте и в образ не попадает.
FROM chrislusf/seaweedfs:4.56
COPY entrypoint.sh /usr/local/bin/pptxgen-entrypoint.sh
EXPOSE 8333
ENTRYPOINT ["/bin/sh", "/usr/local/bin/pptxgen-entrypoint.sh"]
