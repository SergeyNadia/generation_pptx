import { NextResponse, type NextRequest } from "next/server";

import { buildCsp, originOf, STATIC_SECURITY_HEADERS } from "./lib/csp";

/** Next.js 16 Proxy (бывший middleware): CSP с nonce и заголовки безопасности для страниц. */
export function proxy(request: NextRequest) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const s3 = originOf(process.env.S3_PUBLIC_ENDPOINT);
  const csp = buildCsp(nonce, s3 ? [s3] : [], process.env.NODE_ENV === "development");
  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  for (const [name, value] of Object.entries(STATIC_SECURITY_HEADERS)) {
    response.headers.set(name, value);
  }
  return response;
}

export const config = {
  matcher: [
    {
      // API (BFF) отвечает JSON и потоками — CSP ему не нужен; статику Next не трогаем
      source: "/((?!api|_next/static|_next/image|favicon.ico).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
