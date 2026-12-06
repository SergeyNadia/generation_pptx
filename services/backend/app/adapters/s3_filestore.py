"""FileStore на S3 API (SeaweedFS).

Два адреса (раздел 7.3): внутренний `endpoint` — для работы сервиса, публичный
`public_endpoint` — только для подписи ссылок. Подпись S3 зависит от хоста, поэтому ссылка,
подписанная внутренним адресом seaweedfs:8333, в браузере не откроется.
"""

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.keys import validate_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


class ObjectNotFoundError(KeyError):
    """Объекта с таким ключом нет."""


def _client(endpoint: str, access_key: str, secret_key: str, region: str) -> "S3Client":
    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        retries={"max_attempts": 3, "mode": "standard"},
        connect_timeout=5,
        read_timeout=60,
    )
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=config,
    )


class S3FileStore:
    def __init__(
        self,
        *,
        endpoint: str,
        public_endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str = "us-east-1",
    ) -> None:
        self.bucket = bucket
        self._s3 = _client(endpoint, access_key, secret_key, region)
        self._signer = _client(public_endpoint, access_key, secret_key, region)

    def ensure_bucket(self) -> None:
        """Создаёт бакет при старте сервиса, если его ещё нет. Повторный вызов безопасен."""
        try:
            self._s3.head_bucket(Bucket=self.bucket)
        except ClientError as error:
            if _status(error) != 404:
                raise
            self._s3.create_bucket(Bucket=self.bucket)

    def ping(self) -> None:
        self._s3.head_bucket(Bucket=self.bucket)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._s3.put_object(
            Bucket=self.bucket, Key=validate_key(key), Body=data, ContentType=content_type
        )

    def get(self, key: str) -> bytes:
        try:
            response = self._s3.get_object(Bucket=self.bucket, Key=validate_key(key))
        except ClientError as error:
            if _status(error) == 404:
                raise ObjectNotFoundError(key) from error
            raise
        return response["Body"].read()

    def exists(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self.bucket, Key=validate_key(key))
        except ClientError as error:
            if _status(error) == 404:
                return False
            raise
        return True

    def delete(self, key: str) -> None:
        self._s3.delete_object(Bucket=self.bucket, Key=validate_key(key))

    def presign_get(self, key: str, ttl_s: int, download_name: str | None = None) -> str:
        """Подписанная ссылка на скачивание с ограниченным сроком жизни (раздел 6)."""
        params: dict[str, str] = {"Bucket": self.bucket, "Key": validate_key(key)}
        if download_name:
            safe_name = download_name.replace('"', "").replace("\\", "")
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'
        return self._signer.generate_presigned_url("get_object", Params=params, ExpiresIn=ttl_s)


def _status(error: ClientError) -> int:
    meta = error.response.get("ResponseMetadata", {})
    code = error.response.get("Error", {}).get("Code", "")
    if code in ("404", "NoSuchKey", "NoSuchBucket", "NotFound"):
        return 404
    return int(meta.get("HTTPStatusCode", 0))
