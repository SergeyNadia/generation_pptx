import { cookies } from "next/headers";

import {
  SESSION_COOKIE,
  backendBase,
  csrfOk,
  forwardRequestHeaders,
  forwardResponseHeaders,
  targetPath,
} from "@/lib/proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ path: string[] }> };

async function forward(request: Request, context: Context): Promise<Response> {
  const { path } = await context.params;
  const target = targetPath(path);
  if (target === null) return Response.json({ detail: "не найдено" }, { status: 404 });
  if (!csrfOk(request.method, request.headers)) {
    return Response.json({ detail: "запрос отклонён (CSRF)" }, { status: 403 });
  }
  const token = (await cookies()).get(SESSION_COOKIE)?.value;
  const search = new URL(request.url).search;
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  try {
    const upstream = await fetch(`${backendBase()}${target}${search}`, {
      method: request.method,
      headers: forwardRequestHeaders(request.headers, token),
      body: hasBody ? request.body : undefined,
      // потоковая пересылка тела (загрузка файлов) и ответа (SSE)
      ...(hasBody ? { duplex: "half" } : {}),
      cache: "no-store",
      redirect: "manual",
      signal: request.signal,
    } as RequestInit);
    return new Response(upstream.body, {
      status: upstream.status,
      headers: forwardResponseHeaders(upstream.headers),
    });
  } catch {
    return Response.json({ detail: "backend недоступен" }, { status: 502 });
  }
}

export const GET = forward;
export const POST = forward;
