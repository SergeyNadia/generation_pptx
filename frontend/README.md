# frontend

Веб-интерфейс на Next.js 16 + React + TypeScript: вход, чат с запросом, загрузка файлов, ход
задачи, превью слайдов, версии и скачивание `.pptx`.

Браузер общается только с сервером Next.js (BFF), а тот — только с backend через api-lb
(`BACKEND_INTERNAL_URL`). JWT пользователя хранится в httpOnly-cookie и в браузер не попадает.

## Устройство

| Путь | Что там |
|---|---|
| `app/page.tsx`, `app/login/page.tsx` | рабочая страница и страница входа |
| `app/api/backend/[...path]/route.ts` | BFF-прокси в backend: добавляет JWT из cookie, проверяет CSRF-заголовок `x-pptxgen-request` |
| `app/api/session/route.ts` | вход и выход (запись и удаление cookie) |
| `app/api/health/route.ts` | `/api/health` для healthcheck контейнера |
| `components/` | `Workspace`, `Composer` (запрос и файлы), `JobView` (ход задачи), `PresentationPanel` (превью и версии), `LoginForm` |
| `lib/useJobEvents.ts` | SSE-статусы задачи из `GET /jobs/{id}/events` |
| `lib/csp.ts`, `proxy.ts` | Content-Security-Policy с nonce и заголовки безопасности для каждой страницы |
| `lib/api.ts`, `lib/types.ts` | клиент API и типы ответов backend |

## Запуск

```bash
docker compose up -d --build frontend   # http://localhost:3000
```

Локально без Docker (нужен запущенный backend):

```bash
cd frontend
npm ci
BACKEND_INTERNAL_URL=http://localhost:8000 npm run dev
```

## Проверки

```bash
npm run lint && npm run typecheck && npm test && npm run build   # то же: npm run check
npm run e2e        # Playwright: сценарии в e2e/, backend — scripts/e2e_backend.py (режим fake)
```

Из корня репозитория: `make fe-check` и `make fe-e2e`. Юнит-тесты лежат в `tests/` (Vitest),
сквозные — в `e2e/`.

Настройки: `BACKEND_INTERNAL_URL` — адрес backend внутри сети `front`; `COOKIE_SECURE` —
`true` за HTTPS.
