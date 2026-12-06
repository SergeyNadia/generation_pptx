import { cookies } from "next/headers";

import { CSRF_HEADER, SESSION_COOKIE, backendBase, sessionCookieOptions } from "@/lib/proxy";

export const dynamic = "force-dynamic";

/** Вход: логин и пароль → backend /auth/login → JWT в httpOnly-cookie (в ответ браузеру его нет). */
export async function POST(request: Request): Promise<Response> {
  if (request.headers.get(CSRF_HEADER) !== "1") {
    return Response.json({ detail: "запрос отклонён (CSRF)" }, { status: 403 });
  }
  const body = await request.text();
  let upstream: Response;
  try {
    upstream = await fetch(`${backendBase()}/auth/login`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body,
      cache: "no-store",
    });
  } catch {
    return Response.json({ detail: "backend недоступен" }, { status: 502 });
  }
  const data = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok || typeof data.access_token !== "string") {
    return Response.json({ detail: data.detail ?? "неверный логин или пароль" }, { status: upstream.status === 200 ? 502 : upstream.status });
  }
  const maxAge = typeof data.expires_in === "number" ? data.expires_in : 3600;
  const secure = new URL(request.url).protocol === "https:" || process.env.COOKIE_SECURE === "1";
  (await cookies()).set(SESSION_COOKIE, data.access_token, sessionCookieOptions(secure, maxAge));
  return Response.json({ ok: true });
}

/** Выход: cookie удаляется. */
export async function DELETE(request: Request): Promise<Response> {
  if (request.headers.get(CSRF_HEADER) !== "1") {
    return Response.json({ detail: "запрос отклонён (CSRF)" }, { status: 403 });
  }
  (await cookies()).delete(SESSION_COOKIE);
  return Response.json({ ok: true });
}
