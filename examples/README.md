# examples

`library_mode.py` — режим внедрения C: pptxgen как библиотека внутри своего проекта.

Ядро backend (`app.core`) работает через порты `Repository`, `FileStore`, `LlmClient` и
`RunContext`. Проект-хозяин подставляет в них свои реализации. В примере стоят реализации «в
памяти» (`MemoryRepository`, `MemoryFileStore`) и фейковый llm, поэтому он работает без сети и
ключей и сохраняет заготовку `.pptx` с нужным числом слайдов.

```bash
uv run --package pptxgen-backend python examples/library_mode.py out.pptx
```

В своём проекте вместо них подставляются:
- `Repository` поверх своей базы — контрактные тесты лежат в `backend/tests/contracts`;
- `FileStore` поверх своего хранилища;
- `HttpLlmClient` к сервису llm. Модели, инструменты, ключи провайдера и Qdrant при этом
  остаются в сервисах llm, models и mcp.

Режимы A (приложение целиком) и B (REST рядом с проектом, ключ сервиса) описаны в
[docs/deploy.md](../docs/deploy.md).
