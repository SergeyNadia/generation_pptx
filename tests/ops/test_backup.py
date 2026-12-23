"""Этап 12: резервная копия стенда — порядок команд, манифест, проверка целостности,
восстановление; флаги pg_dump / pg_restore — на настоящем Postgres."""

import importlib.util
import os
import shlex
import shutil
import subprocess
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("backup_script", ROOT / "scripts" / "backup.py")
assert _spec
assert _spec.loader
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)


class FakeRunner(backup.Runner):  # type: ignore[name-defined,misc]
    """Пишет в stdout содержимое по имени шага, запоминает stdin и порядок команд."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.received: dict[str, bytes] = {}
        self.fail_on = fail_on

    def run(
        self, args: Sequence[str], stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> None:
        line = tuple(args)
        self.calls.append(line)
        text = " ".join(line)
        if self.fail_on and self.fail_on in text:
            raise RuntimeError(f"сбой: {self.fail_on}")
        if stdout is not None:
            stdout.write(f"DATA[{text}]".encode())
        if stdin is not None:
            self.received[text] = stdin.read()


def joined(runner: FakeRunner) -> list[str]:
    return [" ".join(c) for c in runner.calls]


def test_backup_stops_writers_and_writes_manifest(tmp_path: Path) -> None:
    runner = FakeRunner()
    when = datetime(2026, 12, 7, 3, 4, 5, tzinfo=UTC)
    directory = backup.backup(tmp_path, runner, log=lambda _: None, now=when)
    assert directory.name == "20261207T030405Z"
    calls = joined(runner)
    assert calls[0] == "docker compose stop frontend backend worker llm"
    assert calls[-1] == "docker compose up -d --wait frontend backend worker llm"
    middle = calls[1:-1]
    assert [c.split(" -T ")[1].split()[0] for c in middle] == [
        "postgres", "postgres", "postgres", "mcp", "seaweedfs",
    ]  # fmt: skip
    assert all("pg_dump" in c for c in middle[:3])
    manifest = backup.verify(directory)
    assert set(manifest["files"]) == {
        "postgres-app.dump", "postgres-checkpoints.dump", "postgres-llm.dump",
        "qdrant.snapshot", "seaweedfs.tar",
    }  # fmt: skip


def test_backup_restarts_writers_on_failure(tmp_path: Path) -> None:
    runner = FakeRunner(fail_on="mcp_service.snapshots")
    with pytest.raises(RuntimeError, match="сбой"):
        backup.backup(tmp_path, runner, log=lambda _: None)
    assert joined(runner)[-1] == "docker compose up -d --wait frontend backend worker llm"


def test_verify_detects_tampering(tmp_path: Path) -> None:
    directory = backup.backup(tmp_path, FakeRunner(), log=lambda _: None)
    backup.verify(directory)
    (directory / "qdrant.snapshot").write_bytes(b"tampered")
    with pytest.raises(ValueError, match=r"qdrant\.snapshot"):
        backup.verify(directory)


def test_verify_detects_missing_file(tmp_path: Path) -> None:
    directory = backup.backup(tmp_path, FakeRunner(), log=lambda _: None)
    (directory / "seaweedfs.tar").unlink()
    with pytest.raises(ValueError):
        backup.verify(directory)


def test_restore_feeds_each_file_and_refuses_damaged_copy(tmp_path: Path) -> None:
    directory = backup.backup(tmp_path, FakeRunner(), log=lambda _: None)
    runner = FakeRunner()
    backup.restore(directory, runner, log=lambda _: None)
    calls = joined(runner)
    assert calls[0] == "docker compose stop frontend backend worker llm"
    assert calls[-1] == "docker compose up -d --wait frontend backend worker llm"
    assert calls.index("docker compose stop seaweedfs") < next(
        i for i, c in enumerate(calls) if "tar -C /data -xf -" in c
    )
    restored = dict(runner.received)
    assert len(restored) == 5
    for cmd, data in restored.items():
        assert data.startswith(b"DATA[")
        if "pg_restore" in cmd:
            db = cmd.rsplit("-d ", 1)[1].strip()
            assert f'pg_dump -U "$POSTGRES_USER" -Fc {db}'.encode() in data

    (directory / "postgres-app.dump").write_bytes(b"x")
    untouched = FakeRunner()
    with pytest.raises(ValueError):
        backup.restore(directory, untouched, log=lambda _: None)
    assert untouched.calls == []  # ничего не остановлено и не тронуто


def test_cli_restore_requires_confirmation(tmp_path: Path) -> None:
    directory = backup.backup(tmp_path, FakeRunner(), log=lambda _: None)
    runner = FakeRunner()
    assert backup.main(["restore", str(directory)], runner) == 2
    assert runner.calls == []
    assert backup.main(["verify", str(directory)], runner) == 0
    assert backup.main(["restore", str(directory), "--yes"], runner) == 0


def test_backups_dir_ignored_by_git() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "backups/" in ignored


# ---------------------------------------------------------------- настоящий Postgres


class LocalPostgres(backup.Runner):  # type: ignore[name-defined,misc]
    """`docker compose exec -T postgres sh -c CMD` → `sh -c CMD` против тестового Postgres."""

    def __init__(self, dsn: str) -> None:
        parts = dict(item.split("=", 1) for item in shlex.split(dsn))
        self.env = {
            **os.environ,
            "PGHOST": parts["host"],
            "PGPORT": parts["port"],
            "PGPASSWORD": parts["password"],
            "POSTGRES_USER": parts["user"],
        }

    def run(
        self, args: Sequence[str], stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> None:
        assert tuple(args[:6]) == ("docker", "compose", "exec", "-T", "postgres", "sh")
        subprocess.run(["sh", "-c", args[-1]], stdin=stdin, stdout=stdout, env=self.env, check=True)


@pytest.mark.integration
def test_pg_dump_restore_flags_roundtrip(tmp_path: Path) -> None:
    import psycopg

    dsn = os.environ.get("TEST_PG_ADMIN_DSN")
    if not dsn:
        pytest.skip("нет TEST_PG_ADMIN_DSN")
    if shutil.which("pg_dump") is None or shutil.which("sh") is None:
        pytest.skip("нужны pg_dump и sh в PATH")
    db = f"backup_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {db}")
    try:
        target = dsn.replace("dbname=postgres", f"dbname={db}")
        with psycopg.connect(target, autocommit=True) as conn:
            conn.execute("CREATE TABLE jobs (id int primary key, text text)")
            conn.execute("INSERT INTO jobs VALUES (1, 'первая'), (2, 'вторая')")
        runner = LocalPostgres(dsn)
        dump_step = next(s for s in backup.backup_steps() if s.name == "postgres:app")
        restore_step = next(s for s in backup.restore_steps() if s.name == "postgres:app")
        dump = tmp_path / "app.dump"
        with dump.open("wb") as handle:
            runner.run(tuple(a.replace(" app", f" {db}") for a in dump_step.args), stdout=handle)
        assert dump.read_bytes()[:5] == b"PGDMP"  # custom-формат pg_dump
        with psycopg.connect(target, autocommit=True) as conn:  # «авария»
            conn.execute("DELETE FROM jobs WHERE id = 1")
            conn.execute("CREATE TABLE junk (x int)")
            conn.execute("ALTER TABLE jobs ADD COLUMN extra int")
        with dump.open("rb") as handle:
            args = tuple(a.replace("-d app", f"-d {db}") for a in restore_step.args)
            runner.run(args, stdin=handle)
        with psycopg.connect(target) as conn:
            rows = conn.execute("SELECT id, text FROM jobs ORDER BY id").fetchall()
            columns = conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name='jobs'"
            ).fetchall()
        assert rows == [(1, "первая"), (2, "вторая")]
        assert sorted(c[0] for c in columns) == ["id", "text"]
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
