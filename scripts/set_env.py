"""Подставить значения в .env (CI: секреты из GitHub Secrets, без вывода значений в лог).

    python3 scripts/set_env.py .env OPENROUTER_API_KEY LANGFUSE_SECRET_KEY LLM_PROVIDER_MODE=real

`ИМЯ` — значение берётся из переменной окружения с тем же именем (пустое — ошибка);
`ИМЯ=значение` — значение задано явно (только для несекретных настроек). Строка с ключом
заменяется на месте, отсутствующий ключ дописывается в конец. В stdout — только имена.
"""

import os
import re
import sys
from pathlib import Path

NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


def apply(text: str, values: dict[str, str]) -> str:
    lines = text.splitlines()
    left = dict(values)
    for index, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in left and "=" in line and not line.lstrip().startswith("#"):
            lines[index] = f"{key}={left.pop(key)}"
    lines += [f"{key}={value}" for key, value in left.items()]
    return "\n".join(lines) + "\n"


def parse(args: list[str], environ: dict[str, str]) -> dict[str, str]:
    values = {}
    for arg in args:
        name, sep, value = arg.partition("=")
        if not NAME.match(name):
            raise ValueError(f"неверное имя: {name!r}")
        if not sep:
            value = environ.get(name, "")
            if not value:
                raise ValueError(f"{name}: переменная окружения пуста")
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name}: перевод строки в значении")
        values[name] = value
    return values


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[0])
    try:
        values = parse(argv[1:], dict(os.environ))
    except ValueError as error:
        print(f"ошибка: {error}", file=sys.stderr)
        return 1
    path.write_text(apply(path.read_text(encoding="utf-8"), values), encoding="utf-8")
    print(f"{path}: заданы {', '.join(values)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
