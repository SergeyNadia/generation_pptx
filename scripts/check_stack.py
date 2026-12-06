#!/usr/bin/env python3
"""Проверка поднятого стека pptxgen: семь сервисов healthy, сети по матрице 3.5, секреты.

Запуск из корня репозитория после `docker compose up -d --build --wait`:

    python scripts/check_stack.py                       # 7 healthy, сети, секреты
    python scripts/check_stack.py --persistence full    # данные переживают down/up

Нужны только Python 3.10+ и Docker CLI (без зависимостей). Код выхода 0 — всё в порядке.
Проверки соединений выполняются изнутри контейнеров через `docker compose exec`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass

EXPECTED_SERVICES = {"frontend", "backend", "postgres", "mcp", "llm", "qdrant", "seaweedfs"}
INTERNET = ("1.1.1.1", 443)  # без DNS: проверяем сам выход наружу

PY_TCP = (
    "import socket,sys\n"
    "try:\n"
    "    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()\n"
    "except OSError:\n"
    "    sys.exit(1)\n"
)
NODE_TCP = (
    "const [h,p]=process.argv.slice(1);"
    "const s=require('net').connect({host:h,port:+p,timeout:3000});"
    "s.on('connect',()=>{s.destroy();process.exit(0)});"
    "s.on('timeout',()=>process.exit(1));s.on('error',()=>process.exit(1));"
)
PY_ENV = "import json,os;print(json.dumps(sorted(os.environ)))"

# Какие переменные не должны попасть в окружение сервиса (разделы 2.4 и 6).
FORBIDDEN_ENV = {
    "backend": ("OPENROUTER", "LANGFUSE", "QDRANT", "IMAGE_BANK", "MCP_SERVICE_TOKEN"),
    "llm": ("QDRANT", "S3_", "JWT_SECRET", "IMAGE_BANK"),
    "mcp": ("OPENROUTER", "LANGFUSE", "JWT_SECRET", "LLM_DB_PASSWORD", "APP_DB_PASSWORD"),
}


@dataclass(frozen=True)
class Probe:
    source: str
    host: str
    port: int
    expect_open: bool
    hard: bool = True  # False — предупреждение, а не ошибка (например, нет интернета у машины)

    @property
    def label(self) -> str:
        target = "интернет" if (self.host, self.port) == INTERNET else f"{self.host}:{self.port}"
        return f"{self.source} -> {target}"


PROBES = [
    # backend: postgres, seaweedfs, llm — да; mcp, qdrant, интернет — нет
    Probe("backend", "postgres", 5432, True),
    Probe("backend", "seaweedfs", 8333, True),
    Probe("backend", "llm", 8200, True),
    Probe("backend", "mcp", 8100, False),
    Probe("backend", "qdrant", 6333, False),
    Probe("backend", *INTERNET, False),
    # llm: postgres, mcp, интернет — да; qdrant и seaweedfs напрямую — нет
    Probe("llm", "postgres", 5432, True),
    Probe("llm", "mcp", 8100, True),
    Probe("llm", "qdrant", 6333, False),
    Probe("llm", "seaweedfs", 8333, False),
    Probe("llm", *INTERNET, True, hard=False),
    # mcp: qdrant, seaweedfs, интернет (find_image) — да; postgres — нет
    Probe("mcp", "qdrant", 6333, True),
    Probe("mcp", "seaweedfs", 8333, True),
    Probe("mcp", "postgres", 5432, False),
    Probe("mcp", *INTERNET, True, hard=False),
    # frontend: только backend и seaweedfs через сеть front; без интернета
    Probe("frontend", "backend", 8000, True),
    Probe("frontend", "postgres", 5432, False),
    Probe("frontend", "llm", 8200, False),
    Probe("frontend", *INTERNET, False),
]


def run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def compose_ps() -> list[dict[str, str]]:
    result = run(["docker", "compose", "ps", "--all", "--format", "json"])
    if result.returncode != 0:
        raise SystemExit(f"docker compose ps не сработал: {result.stderr.strip()}")
    text = result.stdout.strip()
    if not text:
        return []
    if text.startswith("["):
        return list(json.loads(text))
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def probe_open(probe: Probe) -> bool:
    if probe.source == "frontend":
        cmd = ["node", "-e", NODE_TCP, probe.host, str(probe.port)]
    else:
        cmd = ["python", "-c", PY_TCP, probe.host, str(probe.port)]
    result = run(["docker", "compose", "exec", "-T", probe.source, *cmd], timeout=30)
    return result.returncode == 0


def container_env(service: str) -> list[str]:
    result = run(["docker", "compose", "exec", "-T", service, "python", "-c", PY_ENV])
    if result.returncode != 0:
        raise SystemExit(f"не удалось прочитать окружение {service}: {result.stderr.strip()}")
    return list(json.loads(result.stdout))


# ---------------------------------------------------------------- сохранность данных (этап 1)
# Метка пишется в Postgres, SeaweedFS и Qdrant, стек перезапускается через down/up (тома
# остаются), затем метка читается обратно. Код выполняется внутри контейнеров.

PROBE_FILE = ".stack-probe"
# psql не подставляет переменные в -c, поэтому SQL идёт через stdin; метка — переменная :'m'.
PG_WRITE = (
    "printf '%s\\n' 'CREATE TABLE IF NOT EXISTS pptxgen_probe(marker text PRIMARY KEY);' "
    "\"INSERT INTO pptxgen_probe VALUES (:'m') ON CONFLICT DO NOTHING;\" "
    '| psql -v ON_ERROR_STOP=1 -qAt -U "$POSTGRES_USER" -d postgres -v m="$1"'
)
PG_READ = (
    "printf '%s\\n' \"SELECT count(*) FROM pptxgen_probe WHERE marker = :'m';\" "
    '| psql -v ON_ERROR_STOP=1 -qAt -U "$POSTGRES_USER" -d postgres -v m="$1"'
)
S3_PROBE = (
    "import sys\n"
    "from app.main import make_filestore\n"
    "from app.settings import Settings\n"
    "fs = make_filestore(Settings()); key = 'images/probe/persistence.txt'\n"
    "if sys.argv[1] == 'write':\n"
    "    fs.put(key, sys.argv[2].encode())\n"
    "else:\n"
    "    sys.exit(0 if fs.get(key).decode() == sys.argv[2] else 1)\n"
)
QDRANT_PROBE = (
    "import os, sys, uuid\n"
    "from qdrant_client import QdrantClient, models as m\n"
    "c = QdrantClient(url=os.environ['QDRANT_URL'], api_key=os.environ['QDRANT_API_KEY'])\n"
    "name = 'pptxgen_probe'; pid = str(uuid.uuid5(uuid.NAMESPACE_URL, sys.argv[2]))\n"
    "if sys.argv[1] == 'write':\n"
    "    if not c.collection_exists(name):\n"
    "        c.create_collection(name, vectors_config=m.VectorParams(size=1, distance='Dot'))\n"
    "    c.upsert(name, [m.PointStruct(id=pid, vector=[1.0], payload={'m': sys.argv[2]})])\n"
    "else:\n"
    "    sys.exit(0 if c.retrieve(name, [pid]) else 1)\n"
)


def persistence(mode: str) -> int:
    import pathlib
    import uuid

    probe = pathlib.Path(PROBE_FILE)
    if mode in ("write", "full"):
        marker = uuid.uuid4().hex
        probe.write_text(marker, encoding="utf-8")
        steps = [
            ["postgres", "sh", "-c", PG_WRITE, "probe", marker],
            ["backend", "python", "-c", S3_PROBE, "write", marker],
            ["mcp", "python", "-c", QDRANT_PROBE, "write", marker],
        ]
        for step in steps:
            result = run(["docker", "compose", "exec", "-T", *step])
            if result.returncode != 0:
                print(f"[FAIL] запись метки в {step[0]}: {result.stderr.strip()[-300:]}")
                return 1
        print(f"[OK] метка {marker[:8]}… записана в postgres, seaweedfs, qdrant")
    if mode == "full":
        print("перезапуск: docker compose down && docker compose up -d --wait")
        if run(["docker", "compose", "down"], timeout=300).returncode != 0:
            return 1
        up = run(["docker", "compose", "up", "-d", "--wait", "--wait-timeout", "600"], timeout=700)
        if up.returncode != 0:
            print(up.stderr[-500:])
            return 1
    if mode in ("check", "full"):
        if not probe.exists():
            print(f"нет файла {PROBE_FILE}: сначала --persistence write")
            return 1
        marker = probe.read_text(encoding="utf-8").strip()
        pg = run(["docker", "compose", "exec", "-T", "postgres", "sh", "-c", PG_READ, "p", marker])
        s3 = run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "backend",
                "python",
                "-c",
                S3_PROBE,
                "check",
                marker,
            ]
        )
        qd = run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "mcp",
                "python",
                "-c",
                QDRANT_PROBE,
                "check",
                marker,
            ]
        )
        results = {
            "postgres": pg.returncode == 0 and pg.stdout.strip() == "1",
            "seaweedfs": s3.returncode == 0,
            "qdrant": qd.returncode == 0,
        }
        for name, ok in results.items():
            print(f"  [{'OK' if ok else 'FAIL'}] {name}: метка {'на месте' if ok else 'потеряна'}")
        return 0 if all(results.values()) else 1
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if len(sys.argv) == 3 and sys.argv[1] == "--persistence":
        if sys.argv[2] not in ("write", "check", "full"):
            raise SystemExit("--persistence write | check | full")
        return persistence(sys.argv[2])
    failures = 0
    warnings = 0

    print("== Сервисы")
    states = {row.get("Service", ""): row for row in compose_ps()}
    for name in sorted(EXPECTED_SERVICES):
        row = states.get(name)
        state = (row or {}).get("State", "нет")
        health = (row or {}).get("Health", "")
        ok = state == "running" and health == "healthy"
        failures += not ok
        print(f"  [{'OK' if ok else 'FAIL'}] {name}: {state} {health}".rstrip())
    extra = set(states) - EXPECTED_SERVICES
    if extra:
        failures += 1
        print(f"  [FAIL] лишние сервисы: {sorted(extra)}")
    if failures:
        print("\nСервисы не в состоянии healthy — сетевые проверки пропущены.")
        return 1

    print("\n== Сети (матрица доступа 3.5)")
    for probe in PROBES:
        is_open = probe_open(probe)
        good = is_open == probe.expect_open
        expected = "открыт" if probe.expect_open else "закрыт"
        actual = "открыт" if is_open else "закрыт"
        if good:
            mark = "OK"
        elif probe.hard:
            mark, failures = "FAIL", failures + 1
        else:
            mark, warnings = "WARN", warnings + 1
        print(f"  [{mark}] {probe.label}: {actual} (ожидалось: {expected})")

    print("\n== Секреты в окружении контейнеров")
    for service, prefixes in FORBIDDEN_ENV.items():
        leaked = [k for k in container_env(service) if k.startswith(prefixes)]
        failures += bool(leaked)
        print(f"  [{'FAIL' if leaked else 'OK'}] {service}: {leaked or 'чужих ключей нет'}")

    print(f"\nИтог: ошибок {failures}, предупреждений {warnings}")
    if warnings:
        print("WARN по интернету у llm/mcp — нормально, если у машины нет выхода в сеть.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
