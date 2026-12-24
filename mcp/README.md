# mcp

MCP-сервер инструментов (Streamable HTTP, путь `/mcp`). Вызовы принимает только от llm, по JWT.
Перед каждой операцией спрашивает backend, разрешена ли она (`/internal/authz/check`), и кэширует
ответ в Redis. Моделей не вызывает.

Файлы передаются ключами S3, а не байтами: mcp сам читает и пишет SeaweedFS. В Qdrant тоже
ходит только mcp.

## Инструменты

| Инструмент | Что делает | Код |
|---|---|---|
| `scan_file` | антивирус ClamAV (`clamd` внутри контейнера) или проверка сигнатур | `antivirus.py` |
| `parse_document` | Docling (+OCR Tesseract) в отдельном процессе с таймаутом → `parsed/` | `parsing.py`, `docling_worker.py` |
| `find_image` | картинка из Unsplash или Pexels по английскому запросу: защита от SSRF, проверка формата и размера; `exclude` пропускает картинки, уже стоящие на других слайдах | `images.py` |
| `build_pptx` | сборка `.pptx` из SlideSpec: макеты, таблицы, диаграммы, картинки, анимации | `decks/builder.py` |
| `inspect_pptx` | структура для Editor-агента (фигуры с ролями title/body/subtitle) и хэши слайдов | `decks/editing.py` |
| `edit_pptx` | 9 операций правки и сверка: нетронутые слайды остаются побитово исходными | `decks/editing.py` |
| `check_pptx` | детерминированные проверки: пустые слайды, текст не влезает, внешние ссылки | `decks/checks.py` |
| `render_preview` | `.pptx` → PDF (LibreOffice) → PNG по слайду | `render.py` |
| `index_chunks`, `search_chunks` | Retriever: запись точек и гибридный поиск (dense + sparse → RRF → ColBERT) | `retriever.py`, `qdrant_tools.py` |
| `check_prompt`, `put_eval_file` | для оценки и автоисправления промптов (scope `eval`) | `prompt_check.py`, `server.py` |

Новый текст из ответа модели проходит фильтр вывода (`decks/output_filter.py`): ссылки
только по белому списку, без управляющих символов.

## Настройки

`BACKEND_URL`, `REDIS_URL`, `S3_*`, `QDRANT_*`, `DENSE_DIM`, `COLBERT_DIM`
(должны совпадать с models), `IMAGE_BANK`, `IMAGE_BANK_API_KEY`, `IMAGE_BANK_ALLOWED_HOSTS`,
`ANTIVIRUS_MODE` (`clamav` или `signature`), `TOOL_TIMEOUT_S`, `ALLOWED_LINK_HOSTS`,
`MCP_ALLOWED_HOSTS`.

В образе есть ClamAV с базами, LibreOffice и Docling с моделями (`requirements-docling.txt`,
PyTorch в CPU-сборке). Поэтому первая сборка долгая.

## Тесты

```bash
uv run pytest mcp/tests
uv run pytest -m integration mcp/tests     # с тестовым Qdrant (make test-infra-up)
```

Часть тестов работает только в Linux: им нужны `sh`, `killpg` и unix-сокет clamd. На Windows
они пропускаются, запускай их в WSL или в CI. Для тестов Docling нужен `TEST_DOCLING_PYTHON` —
интерпретатор, в котором установлен Docling. Для тестов антивируса нужен `TEST_CLAMD_SOCKET`.
