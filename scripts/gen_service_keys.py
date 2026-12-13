#!/usr/bin/env python3
"""Ключи JWT сервисов и пароли в .env (JWT между сервисами, Ed25519).

    uv run python scripts/gen_service_keys.py              # или: make env

- .env нет — копируется .env.example, генерируются ключи Ed25519 backend, worker, llm и mcp,
  все change-me заменяются случайными значениями;
- .env есть — дописываются переменные, которых в нём нет (новые из шаблона; их change-me —
  случайные), генерируются недостающие ключи. Существующие значения не меняются: пароли
  Postgres и S3 в уже созданных томах останутся рабочими;
- переименованные переменные (REDIS_LLM_PASSWORD → REDIS_MODELS_PASSWORD,
  LLM_PREFETCH_DENSE_MODEL → MODELS_PREFETCH_DENSE_MODEL) переносят значение в новое имя;
- устаревшие переменные (LLM_SERVICE_TOKEN, MCP_SERVICE_TOKEN, S3_PUBLIC_ENDPOINT,
  SIGNED_URL_TTL_S и старые имена переименованных) комментируются.

Значения секретов скрипт не печатает.
"""

import argparse
import re
import secrets
import string
import sys
from pathlib import Path

from pptxgen_contracts.service_auth import KeyConfigError, generate_keypair, public_key_of

SERVICES = ("BACKEND", "WORKER", "LLM", "MCP")
PLACEHOLDER = "change-me"
RENAMED = {
    "REDIS_LLM_PASSWORD": "REDIS_MODELS_PASSWORD",
    "LLM_PREFETCH_DENSE_MODEL": "MODELS_PREFETCH_DENSE_MODEL",
}
OBSOLETE = {
    "LLM_SERVICE_TOKEN",
    "MCP_SERVICE_TOKEN",
    "S3_PUBLIC_ENDPOINT",
    "SIGNED_URL_TTL_S",
    *RENAMED,
}
LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
ALPHABET = string.ascii_letters + string.digits


def random_secret(length: int = 32) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def parse(lines: list[str]) -> dict[str, str]:
    values = {}
    for line in lines:
        match = LINE.match(line.strip())
        if match:
            values[match.group(1)] = match.group(2)
    return values


def set_value(lines: list[str], key: str, value: str) -> None:
    for index, line in enumerate(lines):
        match = LINE.match(line.strip())
        if match and match.group(1) == key:
            lines[index] = f"{key}={value}"
            return
    lines.append(f"{key}={value}")


def update(env_text: str | None, template_text: str) -> tuple[str, list[str]]:
    """Новый текст .env и список действий (без значений секретов)."""
    report: list[str] = []
    fresh = env_text is None
    lines = (template_text if fresh else env_text or "").splitlines()
    template = parse(template_text.splitlines())
    current = parse(lines)
    added = [key for key in template if key not in current]
    carried = {RENAMED[old]: value for old, value in current.items() if old in RENAMED}
    if added and not fresh:
        lines += ["", "# ── добавлено scripts/gen_service_keys.py (новые переменные шаблона) ──"]
        lines += [f"{key}={carried.get(key, template[key])}" for key in added]
        report.append(f"добавлены переменные: {', '.join(added)}")
        moved = [key for key in added if key in carried]
        if moved:
            report.append(f"значения перенесены из старых имён: {', '.join(moved)}")
    for index, line in enumerate(lines):
        match = LINE.match(line.strip())
        if match and match.group(1) in OBSOLETE:
            lines[index] = f"# устарело (новая схема сервисов): {line}"
            report.append(f"закомментирована устаревшая {match.group(1)}")
    values = parse(lines)
    replaceable = set(values) if fresh else set(added) - set(carried)
    for key in sorted(replaceable):
        if values.get(key) == PLACEHOLDER:
            set_value(lines, key, random_secret(48 if key == "JWT_SECRET" else 32))
            report.append(f"{key}: случайное значение")
    values = parse(lines)
    for service in SERVICES:
        private, public = f"{service}_JWT_PRIVATE_KEY", f"{service}_JWT_PUBLIC_KEY"
        existing = values.get(private, "")
        if existing:
            try:
                expected = public_key_of(existing)
            except KeyConfigError as error:
                raise SystemExit(f"{private}: {error}") from error
            if values.get(public) != expected:
                set_value(lines, public, expected)
                report.append(f"{public}: пересчитан по закрытому ключу")
            continue
        new_private, new_public = generate_keypair()
        set_value(lines, private, new_private)
        set_value(lines, public, new_public)
        report.append(f"{service.lower()}: новая пара ключей Ed25519")
    return "\n".join(lines).rstrip("\n") + "\n", report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--template", type=Path, default=Path(".env.example"))
    args = parser.parse_args(argv)
    template = args.template.read_text(encoding="utf-8")
    existing = args.env.read_text(encoding="utf-8") if args.env.exists() else None
    text, report = update(existing, template)
    args.env.write_text(text, encoding="utf-8")
    action = "создан" if existing is None else "обновлён"
    print(f"{args.env}: {action}")
    for item in report or ["всё уже на месте"]:
        print(f"  - {item}")
    if PLACEHOLDER in parse(text.splitlines()).values():
        left = [k for k, v in parse(text.splitlines()).items() if v == PLACEHOLDER]
        print(f"осталось заменить change-me: {', '.join(left)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
