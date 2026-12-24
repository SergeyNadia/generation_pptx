# seaweedfs

Файловое хранилище SeaweedFS 4.56 с S3 API (`docker/Dockerfile`, запуск — `docker/entrypoint.sh`,
данные — том `seaweed_data`). Один бакет `S3_BUCKET`, ключи доступа — `S3_ACCESS_KEY` и
`S3_SECRET_KEY`; анонимный доступ запрещён.

Что лежит (формат ключей — `libs/contracts/pptxgen_contracts/storage_keys.py`, в каждом
ключе есть `owner_id`):

| Префикс | Что | Кто пишет |
|---|---|---|
| `uploads/` | загруженные файлы (сначала в карантине до антивируса) | backend |
| `parsed/` | разобранные Docling документы | mcp |
| `images/` | картинки из банка | mcp |
| `versions/` | `.pptx` каждой версии презентации | mcp |
| `previews/` | PNG-превью слайдов | mcp |

Наружу порт не открыт: файлы пользователю отдаёт backend. Сеть `storage` видят только backend
и mcp; llm и worker сюда не ходят.
