"""Резервная копия и восстановление стенда pptxgen (этап 12, раздел 10.2).

    python scripts/backup.py backup  [--out backups]      # → backups/<время>/
    python scripts/backup.py restore backups/<время>      # с подтверждением --yes
    python scripts/backup.py verify  backups/<время>      # только контрольные суммы

Что копируется:
- Postgres: три базы (app, checkpoints, llm) — `pg_dump -Fc` внутри контейнера postgres;
- Qdrant: снимок коллекции chunks — через mcp (только он знает ключ Qdrant, раздел 2.4);
- SeaweedFS: каталог тома /data — tar внутри контейнера seaweedfs.

На время копии останавливаются frontend, backend, worker и llm: новых записей нет ни в базах,
ни в S3, ни в Qdrant (mcp пишет только по вызовам backend и worker), поэтому три хранилища
согласованы между собой. mcp, postgres, qdrant, seaweedfs и redis продолжают работать.
Сервисы запускаются обратно и при ошибке. Очередь Redis в копию не входит: состояние задач —
в Postgres, задачу из потерянной очереди продолжает POST /jobs/{id}/resume.
Секреты в копию не попадают (.env хранится отдельно), но данные пользователей — да:
каталог backups/ не коммитится и должен храниться как персональные данные.
"""

import argparse
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

DATABASES = ("app", "checkpoints", "llm")
WRITERS = ("frontend", "backend", "worker", "llm")
COMPOSE = ("docker", "compose")
FORMAT_VERSION = 1


@dataclass(frozen=True)
class Step:
    name: str
    args: tuple[str, ...]
    file: str | None = None  # stdout → файл (backup) или файл → stdin (restore)


class Runner:
    """Выполняет команды; в тестах подменяется записью команд."""

    def run(
        self, args: Sequence[str], stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> None:
        completed = subprocess.run(  # команды собраны здесь, без shell
            list(args), stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, check=False
        )
        if completed.returncode != 0:
            tail = completed.stderr.decode(errors="replace").strip().splitlines()[-3:]
            raise RuntimeError(
                f"{' '.join(args[:6])}…: код {completed.returncode}: {' | '.join(tail)}"
            )


def _exec(service: str, *command: str) -> tuple[str, ...]:
    return (*COMPOSE, "exec", "-T", service, *command)


def backup_steps() -> list[Step]:
    steps = [
        Step(
            f"postgres:{db}",
            _exec("postgres", "sh", "-c", f'pg_dump -U "$POSTGRES_USER" -Fc {db}'),
            f"postgres-{db}.dump",
        )
        for db in DATABASES
    ]
    steps.append(
        Step(
            "qdrant",
            _exec("mcp", "python", "-m", "mcp_service.snapshots", "backup"),
            "qdrant.snapshot",
        )
    )
    steps.append(
        Step(
            "seaweedfs", _exec("seaweedfs", "tar", "-C", "/data", "-cf", "-", "."), "seaweedfs.tar"
        )
    )
    return steps


def restore_steps() -> list[Step]:
    steps = [
        Step(
            f"postgres:{db}",
            _exec(
                "postgres",
                "sh",
                "-c",
                f'pg_restore -U "$POSTGRES_USER" --clean --if-exists --single-transaction -d {db}',
            ),
            f"postgres-{db}.dump",
        )
        for db in DATABASES
    ]
    steps.append(
        Step(
            "qdrant",
            _exec("mcp", "python", "-m", "mcp_service.snapshots", "restore"),
            "qdrant.snapshot",
        )
    )
    # том SeaweedFS меняется при остановленном сервере: иначе он держит открытые файлы
    steps.append(Step("seaweedfs:stop", (*COMPOSE, "stop", "seaweedfs")))
    steps.append(
        Step(
            "seaweedfs",
            (
                *COMPOSE,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "-u",
                "0",  # tar под root сохраняет владельцев файлов тома как в копии
                "--entrypoint",
                "sh",
                "seaweedfs",
                "-c",
                "find /data -mindepth 1 -delete && tar -C /data -xf -",
            ),
            "seaweedfs.tar",
        )
    )
    steps.append(Step("seaweedfs:start", (*COMPOSE, "up", "-d", "--wait", "seaweedfs")))
    return steps


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify(directory: Path) -> dict[str, Any]:
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"нет {manifest_path}")
    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT_VERSION:
        raise ValueError(f"неизвестный формат копии: {manifest.get('format')}")
    expected = {s.file for s in restore_steps() if s.file}
    files: dict[str, dict[str, object]] = manifest["files"]
    if set(files) != expected:
        raise ValueError(f"состав копии не совпадает: {sorted(set(files) ^ expected)}")
    for name, meta in files.items():
        path = directory / name
        if (
            not path.is_file()
            or path.stat().st_size != meta["bytes"]
            or sha256(path) != meta["sha256"]
        ):
            raise ValueError(f"{name}: файл повреждён или изменён")
    return manifest


def _with_writers_stopped(
    runner: Runner, action: Callable[[], None], log: Callable[[str], None]
) -> None:
    log(f"останавливаю {', '.join(WRITERS)}")
    runner.run((*COMPOSE, "stop", *WRITERS))
    try:
        action()
    finally:
        log(f"запускаю {', '.join(WRITERS)}")
        runner.run((*COMPOSE, "up", "-d", "--wait", *WRITERS))


def backup(
    out: Path, runner: Runner, log: Callable[[str], None] = print, now: datetime | None = None
) -> Path:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    directory = out / stamp
    directory.mkdir(parents=True, exist_ok=False)
    files: dict[str, dict[str, object]] = {}

    def run() -> None:
        for step in backup_steps():
            if step.file is None:
                continue
            path = directory / step.file
            log(f"копия {step.name} → {path.name}")
            with path.open("wb") as handle:
                runner.run(step.args, stdout=handle)
            if path.stat().st_size == 0:
                raise RuntimeError(f"{step.name}: пустая копия")
            files[step.file] = {"bytes": path.stat().st_size, "sha256": sha256(path)}

    _with_writers_stopped(runner, run, log)
    manifest = {
        "format": FORMAT_VERSION,
        "created": stamp,
        "databases": list(DATABASES),
        "files": files,
    }
    (directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    log(f"готово: {directory}")
    return directory


def restore(directory: Path, runner: Runner, log: Callable[[str], None] = print) -> None:
    verify(directory)  # повреждённую копию не начинаем восстанавливать

    def run() -> None:
        for step in restore_steps():
            log(f"восстановление {step.name}")
            if step.file is None:
                runner.run(step.args)
                continue
            with (directory / step.file).open("rb") as handle:
                runner.run(step.args, stdin=handle)

    _with_writers_stopped(runner, run, log)
    log("восстановлено; проверьте: python scripts/check_stack.py")


def main(argv: list[str] | None = None, runner: Runner | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python scripts/backup.py")
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("backup", help="сделать копию")
    make.add_argument("--out", type=Path, default=Path("backups"))
    check = sub.add_parser("verify", help="проверить контрольные суммы копии")
    check.add_argument("directory", type=Path)
    back = sub.add_parser("restore", help="восстановить стенд из копии (данные заменяются)")
    back.add_argument("directory", type=Path)
    back.add_argument(
        "--yes", action="store_true", help="подтверждение: текущие данные будут заменены"
    )
    args = parser.parse_args(argv)
    runner = runner or Runner()
    try:
        if args.command == "backup":
            backup(args.out, runner)
        elif args.command == "verify":
            manifest = verify(args.directory)
            print(f"копия {manifest['created']} цела: {len(manifest['files'])} файлов")
        else:
            if not args.yes:
                print("restore заменит все данные стенда; повторите с --yes", file=sys.stderr)
                return 2
            restore(args.directory, runner)
    except (RuntimeError, ValueError) as error:
        print(f"ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
