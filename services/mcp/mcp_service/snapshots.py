"""Резервная копия коллекции Qdrant (этап 12): снимок через REST API Qdrant.

Запускается внутри контейнера mcp — только он знает адрес и ключ Qdrant (раздел 2.4):
    docker compose exec -T mcp python -m mcp_service.snapshots backup  > qdrant.snapshot
    docker compose exec -T mcp python -m mcp_service.snapshots restore < qdrant.snapshot
Снимок пишется в stdout потоком и удаляется из хранилища Qdrant после выгрузки.
Восстановление заменяет коллекцию снимком (`priority=snapshot`).
"""

import sys
from collections.abc import Iterator
from typing import BinaryIO

import httpx

from mcp_service.settings import Settings

CHUNK = 1024 * 1024


class SnapshotClient:
    def __init__(self, url: str, api_key: str, collection: str, timeout_s: float = 600) -> None:
        self.collection = collection
        self.http = httpx.Client(
            base_url=url.rstrip("/"), headers={"api-key": api_key}, timeout=timeout_s
        )

    def __enter__(self) -> "SnapshotClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.http.close()

    def _path(self, suffix: str = "") -> str:
        return f"/collections/{self.collection}/snapshots{suffix}"

    def create(self) -> str:
        response = self.http.post(self._path(), params={"wait": "true"})
        response.raise_for_status()
        return str(response.json()["result"]["name"])

    def download(self, name: str) -> Iterator[bytes]:
        with self.http.stream("GET", self._path(f"/{name}")) as response:
            response.raise_for_status()
            yield from response.iter_bytes(CHUNK)

    def delete(self, name: str) -> None:
        self.http.delete(self._path(f"/{name}"), params={"wait": "true"}).raise_for_status()

    def backup(self, out: BinaryIO) -> int:
        name = self.create()
        size = 0
        try:
            for block in self.download(name):
                out.write(block)
                size += len(block)
        finally:
            self.delete(name)
        return size

    def restore(self, data: BinaryIO) -> None:
        response = self.http.post(
            self._path("/upload"),
            params={"priority": "snapshot", "wait": "true"},
            files={"snapshot": ("restore.snapshot", data, "application/octet-stream")},
        )
        response.raise_for_status()

    def count(self) -> int:
        response = self.http.post(f"/collections/{self.collection}/points/count", json={})
        response.raise_for_status()
        return int(response.json()["result"]["count"])


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {"backup", "restore", "count"}:
        print("usage: python -m mcp_service.snapshots backup|restore|count", file=sys.stderr)
        return 2
    settings = Settings()
    with SnapshotClient(
        settings.qdrant_url,
        settings.qdrant_api_key.get_secret_value(),
        settings.qdrant_collection,
    ) as client:
        if argv[0] == "backup":
            size = client.backup(sys.stdout.buffer)
            print(f"qdrant: снимок {size} байт", file=sys.stderr)
        elif argv[0] == "restore":
            client.restore(sys.stdin.buffer)
            print(f"qdrant: восстановлено, точек {client.count()}", file=sys.stderr)
        else:
            print(client.count())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
