/**
 * BFF-прокси frontend → backend (этап 10).
 *
 * Браузер ходит только на свой origin (`/api/backend/...`), а frontend — только в backend
 * (замечание преподавателя, п. 1): файлы и превью тоже идут этим путём. JWT лежит в httpOnly-cookie и
 * недоступен JavaScript страницы. Сервер Next.js подставляет его в заголовок Authorization
 * и пересылает запрос во внутренний адрес backend (сеть front). Поэтому не нужен CORS,
 * а токен не крадётся через XSS. Пересылаются только разрешённые разделы API.
 */

export const SESSION_COOKIE = "pptxgen_session";
export const CSRF_HEADER = "x-pptxgen-request";
const ALLOWED_ROOTS = new Set(["auth", "jobs", "presentations", "versions"]);
const SEGMENT = /^[A-Za-z0-9_-]{1,64}$/;
const FORWARDED_REQUEST_HEADERS = [
  "content-type",
  "content-length",
  "accept",
  "last-event-id",
  "if-none-match",
];
// Превью и .pptx отдаёт backend (подписанных ссылок на S3 больше нет): нужны кэш и имя файла.
const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "content-length",
  "content-disposition",
  "cache-control",
  "etag",
  "x-accel-buffering",
  "retry-after",
];

export function backendBase(env: Record<string, string | undefined> = process.env): string {
  const value = (env.BACKEND_INTERNAL_URL ?? "").trim();
  return value === "" ? "http://localhost:8000" : value.replace(/\/+$/, "");
}

/** Путь в backend или null, если раздел не разрешён или в пути есть что-то лишнее. */
export function targetPath(segments: string[]): string | null {
  const [root] = segments;
  if (root === undefined || !ALLOWED_ROOTS.has(root)) return null;
  if (!segments.every((s) => SEGMENT.test(s))) return null;
  return "/" + segments.join("/");
}

export function forwardRequestHeaders(source: Headers, token: string | undefined): Headers {
  const result = new Headers();
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = source.get(name);
    if (value !== null) result.set(name, value);
  }
  if (token) result.set("authorization", `Bearer ${token}`);
  return result;
}

export function forwardResponseHeaders(source: Headers): Headers {
  const result = new Headers();
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = source.get(name);
    if (value !== null) result.set(name, value);
  }
  return result;
}

/** Изменяющие запросы должны нести свой заголовок: чужой сайт не может его поставить. */
export function csrfOk(method: string, headers: Headers): boolean {
  if (method === "GET" || method === "HEAD") return true;
  return headers.get(CSRF_HEADER) === "1";
}

export type CookieOptions = {
  httpOnly: true;
  sameSite: "strict";
  secure: boolean;
  path: "/";
  maxAge: number;
};

export function sessionCookieOptions(secure: boolean, maxAgeS: number): CookieOptions {
  return { httpOnly: true, sameSite: "strict", secure, path: "/", maxAge: maxAgeS };
}
