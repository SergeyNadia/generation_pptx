"""Запуск внешних программ (LibreOffice и т. п.) с таймаутом и гарантированным завершением.

Процесс стартует в своей группе; по таймауту группа убивается целиком (SIGKILL), чтобы
не оставались зависшие дочерние процессы soffice. Окружение минимальное, без секретов.
"""

import os
import signal
import subprocess
from collections.abc import Sequence
from pathlib import Path

SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")


class ProcessTimeoutError(TimeoutError):
    pass


class ProcessFailedError(RuntimeError):
    pass


def run_limited(
    args: Sequence[str],
    *,
    timeout_s: float,
    cwd: Path,
    home: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = {key: os.environ[key] for key in SAFE_ENV_KEYS if key in os.environ}
    env["HOME"] = str(home or cwd)  # LibreOffice пишет профиль в HOME: только во временную папку
    env.update(extra_env or {})
    process = subprocess.Popen(  # noqa: S603 — аргументы формирует код, не пользователь
        list(args),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as error:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise ProcessTimeoutError(f"{args[0]}: превышен таймаут {timeout_s:.0f} с") from error
    result = subprocess.CompletedProcess(list(args), process.returncode, stdout, stderr)
    if process.returncode != 0:
        message = stderr.decode(errors="replace").strip()[-300:]
        raise ProcessFailedError(f"{args[0]}: код {process.returncode}: {message}")
    return result
