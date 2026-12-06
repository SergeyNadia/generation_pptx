"use client";

import { useEffect, useState, type FormEvent } from "react";

import { PresentationPanel } from "@/components/PresentationPanel";
import { ApiError, api, describeJobError } from "@/lib/api";
import type { DocumentOut, JobOut } from "@/lib/types";
import { useJobEvents } from "@/lib/useJobEvents";

const STATUS_TEXT: Record<string, string> = {
  queued: "в очереди",
  running: "выполняется",
  needs_input: "нужен ваш ответ",
  succeeded: "готово",
  failed: "ошибка",
  cancelled: "отменено",
};

type Props = { initial: JobOut; onNewJob: (job: JobOut) => void; onStatus?: (job: JobOut) => void };

export function JobView({ initial, onNewJob, onStatus }: Props) {
  const [version, setVersion] = useState(0);
  const live = useJobEvents(initial.id, initial, version);
  const job = live ?? initial;
  const [answer, setAnswer] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [fetched, setFetched] = useState<DocumentOut[] | null>(null);

  // документы со статусами Quality Gate: SSE их не несёт, перечитываем при смене статуса
  useEffect(() => {
    api
      .documents(job.id)
      .then((value) => setFetched(value ?? []))
      .catch(() => setFetched(null));
    onStatus?.(job);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- реагируем только на смену статуса
  }, [job.id, job.status]);

  async function reply(choice?: "source" | "rebuild", event?: FormEvent) {
    event?.preventDefault();
    setError(null);
    try {
      await api.reply(job.id, answer, choice);
      setAnswer("");
      setVersion((v) => v + 1);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Не удалось ответить");
    }
  }

  async function resume() {
    setError(null);
    try {
      await api.resume(job.id);
      setVersion((v) => v + 1);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Не удалось продолжить");
    }
  }

  const documents = fetched ?? job.documents ?? [];
  return (
    <div className="job">
      <section className="card" aria-label="Задача">
        <p className="request">{job.request_text || "(без текста)"}</p>
        <p>
          Статус: <strong data-testid="job-status">{STATUS_TEXT[job.status] ?? job.status}</strong>
          {job.status === "running" && <span className="spinner" aria-hidden />}
          {job.scenario && <span className="muted"> · сценарий {job.scenario}</span>}
          {Number(job.cost_usd) > 0 && <span className="muted"> · ${job.cost_usd}</span>}
        </p>
        {job.status === "needs_input" && job.question && (
          <div className="question">
            <p>{job.question}</p>
            {job.outcome === "ask_pdf_html" ? (
              <div className="row">
                <button type="button" onClick={() => reply("source")}>Это источник данных</button>
                <button type="button" onClick={() => reply("rebuild")}>Пересобрать в .pptx</button>
              </div>
            ) : (
              <form className="row" onSubmit={(e) => reply(undefined, e)}>
                <input value={answer} onChange={(e) => setAnswer(e.target.value)} aria-label="Ответ" required />
                <button type="submit">Ответить</button>
              </form>
            )}
          </div>
        )}
        {job.status === "failed" && (
          <div role="alert" className="error">
            <p>{describeJobError(job.error)}</p>
            <button type="button" onClick={resume}>Продолжить с места остановки</button>
          </div>
        )}
        {documents.length > 0 && (
          <ul className="documents" aria-label="Документы">
            {documents.map((d) => (
              <li key={d.id}>
                {d.filename} — {d.status}
                {d.reject_message && <span className="error"> ({d.reject_message})</span>}
              </li>
            ))}
          </ul>
        )}
        {error && <p role="alert" className="error">{error}</p>}
      </section>
      {job.status === "succeeded" && job.presentation_id && (
        <PresentationPanel key={job.updated_at} presentationId={job.presentation_id} onNewJob={onNewJob} />
      )}
    </div>
  );
}
