"""Этап 12: подстановка секретов CI в .env без вывода значений."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("set_env", ROOT / "scripts" / "set_env.py")
assert _spec
assert _spec.loader
set_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(set_env)


def test_replaces_in_place_and_appends() -> None:
    text = "# OPENROUTER_API_KEY= коммент\nOPENROUTER_API_KEY=\nMODE=fake\nOTHER=1\n"
    result = set_env.apply(text, {"OPENROUTER_API_KEY": "sk-x", "MODE": "real", "NEW": "v"})
    assert (
        result
        == "# OPENROUTER_API_KEY= коммент\nOPENROUTER_API_KEY=sk-x\nMODE=real\nOTHER=1\nNEW=v\n"
    )


def test_values_from_environment_must_be_set() -> None:
    assert set_env.parse(["KEY", "MODE=real"], {"KEY": "secret"}) == {
        "KEY": "secret",
        "MODE": "real",
    }
    with pytest.raises(ValueError, match="пуста"):
        set_env.parse(["KEY"], {})
    with pytest.raises(ValueError, match="перевод строки"):
        set_env.parse(["KEY"], {"KEY": "a\nINJECTED=1"})
    with pytest.raises(ValueError, match="имя"):
        set_env.parse(["bad-name=1"], {})


def test_cli_does_not_print_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = tmp_path / ".env"
    env.write_text("TOKEN=\n", encoding="utf-8")
    import os

    os.environ["TOKEN"] = "very-secret-value"
    try:
        assert set_env.main([str(env), "TOKEN"]) == 0
    finally:
        del os.environ["TOKEN"]
    out = capsys.readouterr()
    assert "very-secret-value" not in out.out + out.err
    assert env.read_text(encoding="utf-8") == "TOKEN=very-secret-value\n"


def test_env_example_works_with_real_mode_overrides() -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    result = set_env.apply(example, {"LLM_PROVIDER_MODE": "real", "OPENROUTER_API_KEY": "k"})
    assert "LLM_PROVIDER_MODE=real" in result.splitlines()
    assert result.count("LLM_PROVIDER_MODE=") == 1
