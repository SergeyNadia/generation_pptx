# libs/contracts — pptxgen-contracts

Общая Python-библиотека контрактов, которой пользуются все Python-сервисы: backend, llm, models
и mcp. Это не сервис, у неё нет Dockerfile. В образы она попадает как пакет uv workspace.

Задача библиотеки: формат каждого вызова между сервисами описан в одном месте. Если в одном
сервисе поменять контракт, тесты других сервисов это поймают.

| Модуль | Что описывает |
|---|---|
| `engine_api.py` | API llm: `JobRequest`, поток `JobEvent`, `JobResult`, `VersionOut`, `UsageOut` |
| `models_api.py` | API models: чат, structured output, векторы, токены |
| `gateway_api.py` | инструменты mcp, Retriever, `AuthzRequest` / `AuthzDecision` |
| `slides.py` | ответы моделей: `Plan`, `SlideSpec`, `EditPlan` (9 операций правки), JSON Schema для провайдера |
| `service_auth.py` | JWT между сервисами (Ed25519, 60 с), ASGI-middleware проверки |
| `storage_keys.py` | формат ключей SeaweedFS и проверка владельца (`owner_of`) |
| `vectors.py` | схема коллекции Qdrant и упаковка ColBERT |
| `parsed.py` | элементы документа после Docling |
| `masking.py` | маскирование персональных данных и ключей перед Langfuse |
| `fake_schema.py` | детерминированный ответ по JSON Schema (режим fake) |
| `cache.py` | кэш Redis или в памяти с префиксом сервиса |
| `health.py` | единый формат `/health` |
| `testing.py` | тестовые ключи сервисов |

```bash
uv run pytest libs/contracts/tests
```
