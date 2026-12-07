/**
 * Заголовки безопасности страниц (этап 12, OWASP A05/A03): CSP с nonce на каждый запрос,
 * запрет встраивания во фреймы, nosniff, строгий Referrer-Policy.
 *
 * Картинки превью идут по подписанным ссылкам прямо из S3 (S3_PUBLIC_ENDPOINT), поэтому
 * его origin добавляется в img-src. Переменная читается на сервере при запросе.
 */

export function originOf(url: string | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

export function buildCsp(nonce: string, imageOrigins: string[], dev: boolean): string {
  const images = ["'self'", "data:", "blob:", ...imageOrigins].join(" ");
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
