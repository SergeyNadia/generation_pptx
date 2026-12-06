"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api";
import { TERMINAL, type JobOut } from "@/lib/types";

/**
 * Статус задачи в реальном времени: SSE `/api/backend/jobs/{id}/events` (событие status на
 * каждое изменение, end — в конечном статусе). При ошибке потока — опрос раз в 2 с.
 * На вопросе пользователю (needs_input) поток закрывается: дальше ход за человеком.
 */
export function useJobEvents(jobId: string, initial?: JobOut, version = 0): JobOut | undefined {
  const [job, setJob] = useState<JobOut | undefined>(initial);

  useEffect(() => {
    let closed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let source: EventSource | undefined;

    const finished = (value: JobOut) => TERMINAL.has(value.status) || value.status === "needs_input";

    const poll = async () => {
      if (closed) return;
      try {
        const value = await api.job(jobId);
        setJob(value);
        if (finished(value)) return;
      } catch {
        /* повторим */
      }
      timer = setTimeout(poll, 2000);
    };

    if (typeof EventSource === "undefined") {
      void poll();
    } else {
      source = new EventSource(`/api/backend/jobs/${jobId}/events`);
      source.addEventListener("status", (event) => {
        const value = JSON.parse((event as MessageEvent<string>).data) as JobOut;
        setJob(value);
        if (finished(value)) source?.close();
      });
      source.addEventListener("end", () => source?.close());
      source.onerror = () => {
        source?.close();
        void poll();
      };
    }
    return () => {
      closed = true;
      source?.close();
      if (timer) clearTimeout(timer);
    };
  }, [jobId, version]);

  return job;
}
