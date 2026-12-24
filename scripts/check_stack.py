#!/usr/bin/env python3
"""Проверка поднятого стека pptxgen: сервисы и реплики healthy, сети, секреты, балансировка.

Запуск из корня репозитория после `docker compose up -d --build --wait`:

    python scripts/check_stack.py                       # сервисы, сети, секреты, балансировщики
    python scripts/check_stack.py --persistence full    # данные переживают down/up

Нужны только Python 3.10+ и Docker CLI (без зависимостей). Код выхода 0 — всё в порядке.
Проверки соединений выполняются изнутри контейнеров через `docker compose exec`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass

EXPECTED_SERVICES = {
    "frontend",
    "api-lb",
    "backend",
    "worker",
    "postgres",
    "redis",
    "llm-lb",
    "llm",
    "mcp-lb",
    "mcp",
    "models-lb",
    "models",
    "qdrant",
    "seaweedfs",
}
SCALED = {"backend", "worker", "llm", "mcp", "models"}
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

# Какие переменные не должны попасть в окружение сервиса (разделы 2.4 и 6, карта уровня 1).
FORBIDDEN_ENV = {
    "backend": ("OPENROUTER", "LANGFUSE", "QDRANT", "IMAGE_BANK", "MCP_URL", "LLM_DB", "MODELS"),
    "worker": ("OPENROUTER", "LANGFUSE", "QDRANT", "IMAGE_BANK", "S3_", "JWT_SECRET", "MCP_URL"),
    "llm": ("QDRANT", "S3_", "JWT_SECRET", "IMAGE_BANK", "OPENROUTER", "APP_DB_PASSWORD"),
    "models": ("QDRANT", "S3_", "JWT_SECRET", "LANGFUSE", "SERVICE_JWT_PRIVATE_KEY", "_DB_"),
    "mcp": ("OPENROUTER", "JWT_SECRET", "LLM_DB_PASSWORD", "APP_DB_PASSWORD", "LANGFUSE"),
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
    # frontend: только балансировщик backend и реплики backend
    Probe("frontend", "api-lb", 8000, True),
    Probe("frontend", "backend", 8000, True),
    Probe("frontend", "seaweedfs", 8333, False),
    Probe("frontend", "llm", 8300, False),
    Probe("frontend", "mcp", 8100, False),
    Probe("frontend", "models", 8200, False),
    Probe("frontend", "postgres", 5432, False),
    Probe("frontend", *INTERNET, False),
    # backend: postgres, seaweedfs, redis, llm-lb — да; mcp, models, qdrant, интернет — нет
    Probe("backend", "postgres", 5432, True),
    Probe("backend", "seaweedfs", 8333, True),
    Probe("backend", "redis", 6379, True),
    Probe("backend", "llm-lb", 8300, True),
    Probe("backend", "mcp-lb", 8100, False),
    Probe("backend", "models-lb", 8200, False),
    Probe("backend", "qdrant", 6333, False),
    Probe("backend", *INTERNET, False),
    # worker: база app, очередь, llm-lb — да; хранилище, mcp, models, интернет — нет
    Probe("worker", "postgres", 5432, True),
    Probe("worker", "redis", 6379, True),
    Probe("worker", "llm-lb", 8300, True),
    Probe("worker", "seaweedfs", 8333, False),
    Probe("worker", "mcp-lb", 8100, False),
    Probe("worker", "models-lb", 8200, False),
    Probe("worker", *INTERNET, False),
    # llm: postgres (checkpoints, llm), mcp-lb, models-lb, интернет (Langfuse) — да;
    # хранилище, qdrant, redis, backend — нет
    Probe("llm", "postgres", 5432, True),
    Probe("llm", "mcp-lb", 8100, True),
    Probe("llm", "models-lb", 8200, True),
    Probe("llm", "seaweedfs", 8333, False),
    Probe("llm", "qdrant", 6333, False),
    Probe("llm", "redis", 6379, False),
    Probe("llm", *INTERNET, True, hard=False),
    # mcp: backend (доступ), qdrant, seaweedfs, redis, интернет (банк картинок) — да;
    # postgres, models, llm — нет
    Probe("mcp", "backend", 8000, True),
    Probe("mcp", "qdrant", 6333, True),
    Probe("mcp", "seaweedfs", 8333, True),
    Probe("mcp", "redis", 6379, True),
    Probe("mcp", "postgres", 5432, False),
    Probe("mcp", "models-lb", 8200, False),
    Probe("mcp", "llm-lb", 8300, False),
    Probe("mcp", *INTERNET, True, hard=False),
    # models: redis (кэш), интернет (OpenRouter) — да; postgres, qdrant, хранилище, mcp — нет
    Probe("models", "redis", 6379, True),
    Probe("models", "postgres", 5432, False),
    Probe("models", "qdrant", 6333, False),
    Probe("models", "seaweedfs", 8333, False),
    Probe("models", "mcp-lb", 8100, False),
    Probe("models", *INTERNET, True, hard=False),
]

# Балансировка: несколько запросов через балансировщик, разные адреса реплик в X-Upstream.
PY_UPSTREAMS = (
    "import sys, urllib.request\n"
    "seen = set()\n"
    "for _ in range(int(sys.argv[2])):\n"
    "    with urllib.request.urlopen(sys.argv[1], timeout=5) as r:\n"
    "        seen.add(r.headers.get('X-Upstream', ''))\n"
    "print(len(seen - {''}))\n"
)
NODE_UPSTREAMS = (
    "const [url,n]=process.argv.slice(1);const seen=new Set();"
    "(async()=>{for(let i=0;i<+n;i++){const r=await fetch(url);"
    "seen.add(r.headers.get('x-upstream')||'');}seen.delete('');console.log(seen.size)})()"
    ".catch(()=>{console.log(0)})"
)
BALANCERS = [
    # (откуда, адрес, сервис-реплики)
    ("frontend", "http://api-lb:8000/health", "backend"),
    ("backend", "http://llm-lb:8300/health", "llm"),
    ("llm", "http://mcp-lb:8100/health", "mcp"),
    ("llm", "http://models-lb:8200/health", "models"),
]
# Межсервисный JWT: без токена llm, mcp и models не пускают, /internal снаружи не виден.
PY_STATUS = (
    "import sys, urllib.request, urllib.error\n"
    "req = urllib.request.Request(sys.argv[1], data=b'{}', method='POST',\n"
    "    headers={'Content-Type': 'application/json', 'Accept': 'application/json'})\n"
    "try:\n"
    "    print(urllib.request.urlopen(req, timeout=5).status)\n"
    "except urllib.error.HTTPError as e:\n"
    "    print(e.code)\n"
)
STATUS_CHECKS = [
    ("backend", "http://llm-lb:8300/v1/jobs", 401, "llm без JWT"),
    ("llm", "http://mcp-lb:8100/mcp", 401, "mcp без JWT"),
    ("llm", "http://models-lb:8200/v1/chat", 401, "models без JWT"),
    ("mcp", "http://backend:8000/internal/authz/check", 401, "доступ без JWT"),
]
NODE_STATUS = (
    "fetch(process.argv[1],{method:'POST',body:'{}',headers:{'content-type':'application/json'}})"
    ".then(r=>console.log(r.status)).catch(()=>console.log(0))"
)
# ACL Redis: пользователь mcp не видит очередь задач.
PY_REDIS_ACL = (
    "import os, redis\n"
    "c = redis.Redis.from_url(os.environ['REDIS_URL'], socket_timeout=3)\n"
    "try:\n"
    "    c.xlen('q:jobs'); print('open')\n"
    "except redis.exceptions.NoPermissionError:\n"
    "    print('denied')\n"
)


def run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def docker_desktop() -> bool:
    """Docker Desktop (Windows, macOS) пускает контейнеры в интернет через свой сетевой стек
    и не выполняет `enable_ip_masquerade: false` у сети front: выход frontend и backend наружу
    там не закрыть средствами compose. На Linux (CI, сервер) опция работает."""
    result = run(["docker", "info", "--format", "{{.OperatingSystem}}"])
    return "docker desktop" in result.stdout.lower()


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


def exec_output(service: str, *cmd: str) -> str:
    result = run(["docker", "compose", "exec", "-T", service, *cmd], timeout=60)
    return result.stdout.strip() if result.returncode == 0 else ""


def expected_replicas() -> dict[str, int]:
    result = run(["docker", "compose", "config", "--format", "json"])
    if result.returncode != 0:
        return dict.fromkeys(SCALED, 1)
    services = json.loads(result.stdout).get("services", {})
    return {
        name: int((services.get(name, {}).get("deploy") or {}).get("replicas") or 1)
        for name in SCALED
    }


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

    print("== Сервисы и реплики")
    rows = compose_ps()
    replicas = expected_replicas()
    by_service: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        by_service.setdefault(row.get("Service", ""), []).append(row)
    for name in sorted(EXPECTED_SERVICES):
        found = by_service.get(name, [])
        healthy = sum(r.get("State") == "running" and r.get("Health") == "healthy" for r in found)
        need = replicas.get(name, 1)
        ok = healthy >= need and healthy == len(found)
        failures += not ok
        print(f"  [{'OK' if ok else 'FAIL'}] {name}: healthy {healthy}/{need}")
    extra = set(by_service) - EXPECTED_SERVICES
    if extra:
        failures += 1
        print(f"  [FAIL] лишние сервисы: {sorted(extra)}")
    if failures:
        print("\nСервисы не в состоянии healthy — сетевые проверки пропущены.")
        return 1

    print("\n== Сети (матрица доступа 3.5)")
    desktop = docker_desktop()
    for probe in PROBES:
        is_open = probe_open(probe)
        good = is_open == probe.expect_open
        expected = "открыт" if probe.expect_open else "закрыт"
        actual = "открыт" if is_open else "закрыт"
        note = ""
        # выход в интернет из сети front: на Docker Desktop не закрывается (см. docker_desktop)
        soft = desktop and (probe.host, probe.port) == INTERNET and not probe.expect_open
        if good:
            mark = "OK"
        elif probe.hard and not soft:
            mark, failures = "FAIL", failures + 1
        else:
            mark, warnings = "WARN", warnings + 1
            if soft:
                note = " — Docker Desktop не закрывает выход сети front; на Linux — ошибка"
        print(f"  [{mark}] {probe.label}: {actual} (ожидалось: {expected}){note}")

    print("\n== Балансировщики (замечания п. 5–6)")
    for source, url, upstream in BALANCERS:
        need = min(2, replicas.get(upstream, 1))
        if source == "frontend":
            out = exec_output(source, "node", "-e", NODE_UPSTREAMS, url, "12")
        else:
            out = exec_output(source, "python", "-c", PY_UPSTREAMS, url, "12")
        seen = int(out) if out.isdigit() else 0
        ok = seen >= need
        failures += not ok
        print(f"  [{'OK' if ok else 'FAIL'}] {url}: реплик ответило {seen} (нужно ≥ {need})")

    print("\n== JWT между сервисами (замечание п. 4)")
    for source, url, expected, label in STATUS_CHECKS:
        out = exec_output(source, "python", "-c", PY_STATUS, url)
        ok = out == str(expected)
        failures += not ok
        print(f"  [{'OK' if ok else 'FAIL'}] {label}: {out or 'нет ответа'} (ожидалось {expected})")
    out = exec_output(
        "frontend", "node", "-e", NODE_STATUS, "http://api-lb:8000/internal/authz/check"
    )
    ok = out == "404"
    failures += not ok
    print(f"  [{'OK' if ok else 'FAIL'}] /internal через api-lb: {out} (ожидалось 404)")

    print("\n== ACL Redis")
    acl = exec_output("mcp", "python", "-c", PY_REDIS_ACL)
    failures += acl != "denied"
    print(
        f"  [{'OK' if acl == 'denied' else 'FAIL'}] mcp → очередь задач q:*: {acl or 'нет ответа'}"
    )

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
