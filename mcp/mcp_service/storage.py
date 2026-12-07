"""Доступ mcp к SeaweedFS по ключу (раздел 3.2): файлы передаются ключами, а не байтами.

Ключ пришёл извне (от llm), поэтому каждый проходит проверку формата и списка префиксов.
"""

from typing import TYPE_CHECKING, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from pptxgen_contracts.storage_keys import validate_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

MAX_READ_BYTES = 100 * 1024 * 1024


class StorageError(Exception):
    pass


class Storage(Protocol):
    def get(self, key: str, allowed_prefixes: tuple[str, ...]) -> bytes: ...
    def put(
        self, key: str, data: bytes, content_type: str, allowed_prefixes: tuple[str, ...]
    ) -> None: ...


class S3Storage:
    def __init__(self, endpoint: str, access_key: str, secret_key: str, bucket: str) -> None:
        self.bucket = bucket
        self._s3: S3Client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=60,
            ),
        )

    def get(self, key: str, allowed_prefixes: tuple[str, ...]) -> bytes:
        validate_key(key, allowed_prefixes)
        try:
            response = self._s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            raise StorageError(f"нет объекта {key}") from error
        if int(response.get("ContentLength", 0)) > MAX_READ_BYTES:
            raise StorageError("объект слишком большой")
        return response["Body"].read()

    def put(
        self, key: str, data: bytes, content_type: str, allowed_prefixes: tuple[str, ...]
    ) -> None:
        validate_key(key, allowed_prefixes)
        self._s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)


class MemoryStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def get(self, key: str, allowed_prefixes: tuple[str, ...]) -> bytes:
        validate_key(key, allowed_prefixes)
        if key not in self.objects:
            raise StorageError(f"нет объекта {key}")
        return self.objects[key]

    def put(
        self, key: str, data: bytes, content_type: str, allowed_prefixes: tuple[str, ...]
    ) -> None:
        validate_key(key, allowed_prefixes)
        self.objects[key] = data
