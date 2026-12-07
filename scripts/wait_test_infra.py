#!/usr/bin/env python3
"""Ждёт тестовые Postgres, Qdrant, SeaweedFS и Redis (`make test-infra-up` или CI), печатает TEST_*.

В stdout — только строки KEY=VALUE (для `>> $GITHUB_ENV`) или, с флагом --export, строки
`export KEY='VALUE'` для bash: eval "$(python scripts/wait_test_infra.py --export)".
Сообщения о ходе ожидания — в stderr. Без зависимостей, Python 3.10+.
"""

import socket
import sys
import time
import urllib.request

ENV = {
    "TEST_PG_ADMIN_DSN": "host=127.0.0.1 port=55432 user=postgres password=pgsuper dbname=postgres",
    "TEST_S3_ENDPOINT": "http://127.0.0.1:18333",
    "TEST_S3_ACCESS_KEY": "testaccess",
    "TEST_S3_SECRET_KEY": "testsecret",
    "TEST_QDRANT_URL": "http://127.0.0.1:6333",
    "TEST_QDRANT_API_KEY": "testqdrantkey",
    "TEST_REDIS_URL": "redis://127.0.0.1:56379/0",
}


def tcp_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    except OSError:
        return False
    return True


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 — локальный адрес
            return bool(response.status == 200)
    except OSError:
        return False


def main(timeout_s: float = 180) -> int:
    checks = {
        "postgres": lambda: tcp_open(55432),  # TCP открывается только после init-скриптов
        "qdrant": lambda: http_ok("http://127.0.0.1:6333/healthz") and tcp_open(6334),
        "seaweedfs": lambda: http_ok("http://127.0.0.1:18333/healthz"),
        "redis": lambda: tcp_open(56379),
    }
    deadline = time.monotonic() + timeout_s
    pending = set(checks)
    while pending and time.monotonic() < deadline:
        for name in sorted(pending):
            if checks[name]():
                print(f"{name}: готов", file=sys.stderr)
                pending.discard(name)
        time.sleep(1)
    if pending:
        print(f"не дождались: {sorted(pending)}", file=sys.stderr)
        return 1
    export = "--export" in sys.argv
    for key, value in ENV.items():
        print(f"export {key}='{value}'" if export else f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
