"use client";

import { useRef, useState, type FormEvent } from "react";

import { ApiError, submitJob } from "@/lib/api";
import type { JobOut } from "@/lib/types";

export const ACCEPT = ".pptx,.docx,.pdf,.html,.htm,.png,.jpg,.jpeg";
const MAX_FILES = 10;
const MAX_MB = 20;

type Props = { onCreated: (job: JobOut) => void; submit?: typeof submitJob };

export function Composer({ onCreated, submit = submitJob }: Props) {
  const [text, setText] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [engine, setEngine] = useState<"graph" | "agent">("graph");
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<{ message: string; details: string[] } | null>(null);
  const input = useRef<HTMLInputElement>(null);

  function choose(list: FileList | null) {
    const chosen = Array.from(list ?? []);
    const tooBig = chosen.filter((f) => f.size > MAX_MB * 1024 * 1024).map((f) => f.name);
    if (chosen.length > MAX_FILES) {
      setError({ message: `Не больше ${MAX_FILES} файлов`, details: [] });
    } else if (tooBig.length) {
      setError({ message: `Файлы больше ${MAX_MB} МБ`, details: tooBig });
    } else {
      setError(null);
    }
    setFiles(chosen.slice(0, MAX_FILES).filter((f) => !tooBig.includes(f.name)));
  }

  async function send(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setProgress(0);
    try {
      const job = await submit(text, files, engine, setProgress);
      setText("");
      setFiles([]);
      if (input.current) input.current.value = "";
      onCreated(job);
    } catch (caught) {
      const apiError = caught instanceof ApiError ? caught : new ApiError(0, "error", "Не удалось отправить");
      setError({ message: apiError.message, details: apiError.details });
    } finally {
      setProgress(null);
    }
  }

  return (
    <form className="card composer" onSubmit={send} aria-label="Новый запрос">
      <textarea
        placeholder="Например: презентация про историю чая на 5 слайдов"
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={3}
        maxLength={4000}
        aria-label="Текст запроса"
      />
      <div className="row">
        <input
          ref={input}
          type="file"
          multiple
          accept={ACCEPT}
          onChange={(e) => choose(e.target.files)}
          aria-label="Файлы"
        />
        <label className="inline">
          Режим
          <select value={engine} onChange={(e) => setEngine(e.target.value as "graph" | "agent")} aria-label="Режим">
            <option value="graph">Граф (baseline)</option>
            <option value="agent">Deep Agent</option>
          </select>
        </label>
        <button type="submit" className="primary" disabled={progress !== null}>
          Отправить
        </button>
      </div>
      {files.length > 0 && <p className="muted">Файлы: {files.map((f) => f.name).join(", ")}</p>}
      {progress !== null && (
        <progress value={progress} max={1} aria-label="Загрузка">
          {Math.round(progress * 100)}%
        </progress>
      )}
      {error && (
        <div role="alert" className="error">
          <p>{error.message}</p>
          {error.details.length > 0 && (
            <ul>
              {error.details.map((d) => (
                <li key={d}>{d}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </form>
  );
}
