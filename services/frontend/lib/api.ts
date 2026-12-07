/**
 * Клиент API для браузера: всё идёт через свой origin `/api/backend/...` (BFF-прокси),
 * токен — в httpOnly-cookie. Изменяющие запросы несут заголовок против CSRF.
 */

import { CSRF_HEADER } from "@/lib/proxy";
import type { ErrorOut, JobOut, PresentationOut } from "@/lib/types";

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public details: string[] = [],
  ) {
    super(message);
  }
}

const ERROR_TEXT: Record<string, string> = {
  budget_exceeded: "Исчерпан бюджет запроса",
  invalid_json: "Модель не вернула корректный ответ после повторов",
  no_usable_documents: "Ни один документ не прошёл проверку качества",
  recursion_limit: "Превышен лимит шагов",
  timeout: "Превышено время выполнения",
  checks_failed: "Презентация не прошла проверки",
  agent_incomplete: "Агент не довёл работу до сохранения",
  verification_failed: "Правка задела слайды, которые не должна была менять",
  no_source: "Нет презентации для изменения",
  edit_failed: "Правку не удалось применить",
  llm_unavailable: "Сервис моделей недоступен",
  internal_error: "Внутренняя ошибка",
};

/** Ошибка задачи «код: подробности» → понятный текст. */
export function describeJobError(error: string | null): string | null {
  if (!error) return null;
  const [code = "", ...rest] = error.split(":");
  const detail = rest.join(":").trim();
  const title = ERROR_TEXT[code.trim()];
  if (!title) return error;
  return detail ? `${title}: ${detail}` : title;
}

export async function toApiError(response: Response): Promise<ApiError> {
  const body = (await response.json().catch(() => ({}))) as ErrorOut;
  const message =
    body.message ??
    (typeof body.detail === "string" ? body.detail : undefined) ??
    `Ошибка ${response.status}`;
  const details = (body.details ?? []).map((d) => (d.filename ? `${d.filename}: ${d.message}` : d.message));
  return new ApiError(response.status, body.code ?? String(response.status), message, details);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.method && init.method !== "GET") headers.set(CSRF_HEADER, "1");
  const response = await fetch(`/api/backend${path}`, { ...init, headers, cache: "no-store" });
  if (!response.ok) throw await toApiError(response);
  return (await response.json()) as T;
}

function json(body: unknown): RequestInit {
  return {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  };
}

export const api = {
  me: () => request<{ owner_id: string; login: string }>("/auth/me"),
  register: (login: string, password: string) => request<unknown>("/auth/register", json({ login, password })),
  async login(login: string, password: string): Promise<void> {
    const response = await fetch("/api/session", {
      method: "POST",
      headers: { "content-type": "application/json", [CSRF_HEADER]: "1" },
      body: JSON.stringify({ login, password }),
    });
    if (!response.ok) throw await toApiError(response);
  },
  async logout(): Promise<void> {
    await fetch("/api/session", { method: "DELETE", headers: { [CSRF_HEADER]: "1" } });
  },
  jobs: () => request<JobOut[]>("/jobs"),
  job: (id: string) => request<JobOut>(`/jobs/${id}`),
  documents: (id: string) => request<JobOut["documents"]>(`/jobs/${id}/documents`),
  reply: (id: string, text: string, choice?: "source" | "rebuild") =>
    request<JobOut>(`/jobs/${id}/reply`, json({ text, ...(choice ? { choice } : {}) })),
  resume: (id: string) => request<JobOut>(`/jobs/${id}/resume`, { method: "POST" }),
  presentation: (id: string) => request<PresentationOut>(`/presentations/${id}`),
  rollback: (id: string, versionId: string) =>
    request<PresentationOut>(`/presentations/${id}/rollback`, json({ version_id: versionId })),
  edit: (id: string, text: string) => request<JobOut>(`/presentations/${id}/edit`, json({ text })),
  /** Адреса файлов — пути backend; браузер берёт их через BFF (свой origin, cookie сессии). */
  download: async (versionId: string) => {
    const link = await request<{ url: string }>(`/versions/${versionId}/download`);
    return { url: viaBff(link.url) };
  },
  previews: async (versionId: string) => {
    const links = await request<{ urls: string[] }>(`/versions/${versionId}/previews`);
    return { urls: links.urls.map(viaBff) };
  },
};

/** Путь backend → путь BFF (`/versions/…` → `/api/backend/versions/…`); чужие адреса — нет. */
export function viaBff(path: string): string {
  if (!path.startsWith("/versions/")) throw new Error("неожиданный адрес файла");
  return `/api/backend${path}`;
}

/** Создание задачи с файлами: XMLHttpRequest, потому что fetch не сообщает прогресс загрузки. */
export function submitJob(
  text: string,
  files: File[],
  engine: "graph" | "agent",
  onProgress: (fraction: number) => void,
): Promise<JobOut> {
  const form = new FormData();
  form.append("text", text);
  form.append("engine", engine);
  for (const file of files) form.append("files", file, file.name);
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/backend/jobs");
    xhr.setRequestHeader(CSRF_HEADER, "1");
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.loaded / event.total);
    };
    xhr.onload = async () => {
      const response = new Response(xhr.responseText, { status: xhr.status });
      if (xhr.status >= 200 && xhr.status < 300) resolve((await response.json()) as JobOut);
      else reject(await toApiError(response));
    };
    xhr.onerror = () => reject(new ApiError(0, "network", "Нет связи с сервером"));
    xhr.send(form);
  });
}
