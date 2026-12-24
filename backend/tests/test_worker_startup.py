"""Воркер стартует без SeaweedFS: он не в сети storage (матрица доступа, check_stack)."""

import pytest
from app import main, worker
from app.settings import Settings
from pydantic import SecretStr


def test_startup_without_files_does_not_touch_s3(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(main, "make_engine", lambda settings: object())
    monkeypatch.setattr(main, "upgrade", lambda engine: calls.append("upgrade"))

    def no_s3(settings: Settings) -> None:
        raise AssertionError("воркер не должен ходить в S3")

    monkeypatch.setattr(main, "make_filestore", no_s3)
    settings = Settings(env="test", jwt_secret=SecretStr("x" * 40), redis_url=SecretStr(""))
    resources = main.startup(settings, attempts=1, with_files=False)
    assert calls == ["upgrade"]
    assert resources.filestore is None
    assert set(resources.checks) == {"postgres"}


def test_worker_main_starts_without_files(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class Stop(Exception):
        pass

    def fake_startup(settings: Settings, **kwargs: object) -> None:
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(worker, "startup", fake_startup)
    monkeypatch.setattr(
        worker,
        "Settings",
        lambda: Settings(
            env="test",
            redis_url=SecretStr("redis://localhost:6379/0"),
            service_jwt_private_key=SecretStr("k"),
        ),
    )
    with pytest.raises(Stop):
        worker.main()
    assert seen.get("with_files") is False
