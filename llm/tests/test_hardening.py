"""Защита Core Engine (OWASP LLM): у агента нет опасных инструментов, в промптах нет секретов,
настройки баз llm (llm_user, базы llm и checkpoints) экранируют пароль."""

from typing import Any

from llm_engine.settings import Settings
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

TRICKY_PASSWORD = "p@ss:w/rd%?#'\" ;"


def test_checkpoints_conninfo_escapes_password() -> None:
    settings = Settings(llm_db_password=SecretStr(TRICKY_PASSWORD))
    params = conninfo_to_dict(settings.checkpoints_conninfo())
    assert params["password"] == TRICKY_PASSWORD
    assert params["dbname"] == "checkpoints"
    assert params["user"] == "llm_user"
    url = settings.llm_db_url()
    assert (url.password, url.database, url.username) == (TRICKY_PASSWORD, "llm", "llm_user")


def test_agent_has_no_shell_or_network_tools() -> None:
    """LLM06: у Deep Agent нет выполнения команд и сети — только наши 4 инструмента и
    виртуальная ФС deepagents в состоянии агента (StateBackend), без доступа к диску."""
    from deepagents import create_deep_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    bound: list[str] = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> "Model":
            bound.extend(getattr(t, "name", None) or t.get("name", "") for t in tools)
            return self

    agent = create_deep_agent(
        model=Model(messages=iter([AIMessage(content="ok")])), tools=[], system_prompt="x"
    )
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]})
    assert bound
    assert not {"execute", "shell", "bash", "fetch", "http_request"} & set(bound)


def test_system_prompts_hold_no_secrets() -> None:
    """LLM07: утечка системного промпта ничего не раскрывает — в нём нет ключей, адресов
    сервисов и данных других пользователей; защита держится на коде, а не на промпте."""
    import re

    from llm_engine.core import prompts
    from llm_engine.core.prompt_fixer import FIXER_SYSTEM
    from llm_engine.core.prompt_store import BUNDLED

    texts = [spec.text for spec in BUNDLED.values()] + [FIXER_SYSTEM]
    texts += [v for k, v in vars(prompts).items() if k.isupper() and isinstance(v, str)]
    assert len(texts) >= 7
    for text in texts:
        assert not re.search(r"https?://|sk-|api[_-]?key|token|password|секрет", text, re.I)
