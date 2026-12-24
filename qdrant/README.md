# qdrant

Векторная база Qdrant 1.20 (`docker/Dockerfile`, дополнение к конфигу — `docker/config.yaml`,
данные — том `qdrant_data`).

Хранит точки чанков документов в коллекции `chunks`. У каждой точки три вектора: dense, sparse
BM25 и ColBERT, а в payload — текст чанка и метаданные: `owner_id`, `job_id`, документ,
заголовки, страницы. Поиск всегда фильтруется по владельцу и задаче.

Доступ только из mcp (Retriever), по ключу `QDRANT_API_KEY`; сеть `vectors`, наружу порт
не открыт. Коллекцию создаёт и сверяет mcp при старте (`mcp/mcp_service/qdrant_store.py`).

Если в `.env` поменять `DENSE_DIM` или `COLBERT_DIM`, mcp откажется стартовать: старые векторы
несовместимы с новыми. Нужно удалить том `qdrant_data` и переиндексировать документы.
Резервная копия коллекции — снимок через REST API Qdrant (`make backup`).
