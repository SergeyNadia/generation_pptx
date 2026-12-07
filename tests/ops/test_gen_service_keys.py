"""scripts/gen_service_keys.py: новый .env и дополнение существующего без порчи паролей."""

import importlib.util
import sys
from pathlib import Path

from pptxgen_contracts.service_auth import (
    ServiceTokenSigner,
    ServiceTokenVerifier,
    parse_trusted_keys,
)

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("gen_keys", REPO / "scripts/gen_service_keys.py")
assert spec
assert spec.loader
gen = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gen
spec.loader.exec_module(gen)
TEMPLATE = (REPO / ".env.example").read_text(encoding="utf-8")


def test_fresh_env_gets_keys_and_random_secrets(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    assert gen.main(["--env", str(env), "--template", str(REPO / ".env.example")]) == 0
    values = gen.parse(env.read_text(encoding="utf-8").splitlines())
    assert "change-me" not in values.values()
    assert len(values["JWT_SECRET"]) >= 48
    for service in ("BACKEND", "WORKER", "MCP"):
        private = values[f"{service}_JWT_PRIVATE_KEY"]
        assert private
        assert values[f"{service}_JWT_PUBLIC_KEY"] == gen.public_key_of(private)
    # ключи из .env действительно работают: mcp проверяет подпись backend
    token = ServiceTokenSigner("backend", values["BACKEND_JWT_PRIVATE_KEY"]).sign("mcp", "u1")
    trusted = parse_trusted_keys(f"backend:{values['BACKEND_JWT_PUBLIC_KEY']}")
    assert ServiceTokenVerifier("mcp", trusted).verify(token).subject == "u1"


def test_existing_env_keeps_passwords_and_gets_new_variables() -> None:
    old = "\n".join(
        [
            "APP_DB_PASSWORD=change-me",  # том Postgres создан с этим паролем — не трогаем
            "JWT_SECRET=my-own-secret",
            "LLM_SERVICE_TOKEN=old-token",
            "S3_PUBLIC_ENDPOINT=http://localhost:8333",
        ]
    )
    text, report = gen.update(old, TEMPLATE)
    values = gen.parse(text.splitlines())
    assert values["APP_DB_PASSWORD"] == "change-me"
    assert values["JWT_SECRET"] == "my-own-secret"
    assert "LLM_SERVICE_TOKEN" not in values  # устаревшая — закомментирована
    assert "# устарело" in text
    assert values["REDIS_MCP_PASSWORD"] not in ("", "change-me")  # новая — случайная
    assert values["BACKEND_REPLICAS"] == "2"
    assert values["MCP_JWT_PRIVATE_KEY"]
    assert any("новая пара ключей" in item for item in report)
    again, _ = gen.update(text, TEMPLATE)
    assert gen.parse(again.splitlines()) == values  # повторный запуск ничего не меняет


def test_report_never_contains_secret_values() -> None:
    text, report = gen.update(None, TEMPLATE)
    values = gen.parse(text.splitlines())
    secrets = [v for k, v in values.items() if ("KEY" in k or "PASSWORD" in k) and len(v) > 8]
    joined = "\n".join(report)
    assert secrets
    assert not any(secret in joined for secret in secrets)
