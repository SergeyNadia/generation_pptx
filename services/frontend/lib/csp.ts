/**
 * Заголовки безопасности страниц (этап 12, OWASP A05/A03): CSP с nonce на каждый запрос,
 * запрет встраивания во фреймы, nosniff, строгий Referrer-Policy.
 *
 * Браузер ходит только на свой origin (замечание преподавателя, п. 1: frontend связан только
 * с backend): превью и .pptx отдаёт backend через BFF /api/backend, хранилище S3 наружу не
 * видно. Поэтому в img-src и connect-src — только 'self'.
 */

export function buildCsp(nonce: string, dev: boolean): string {
  const images = ["'self'", "data:", "blob:"].join(" ");
  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    `style-src 'self' 'nonce-${nonce}'`,
    `img-src ${images}`,
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

export const STATIC_SECURITY_HEADERS: Record<string, string> = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
};
