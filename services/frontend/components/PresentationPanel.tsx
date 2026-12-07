"use client";

import { useEffect, useState, type FormEvent } from "react";

import { ApiError, api } from "@/lib/api";
import type { JobOut, PresentationOut, VersionOut } from "@/lib/types";

type Props = { presentationId: string; onNewJob: (job: JobOut) => void };

export function PresentationPanel({ presentationId, onNewJob }: Props) {
  const [presentation, setPresentation] = useState<PresentationOut | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [previews, setPreviews] = useState<string[]>([]);
  const [editText, setEditText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    api
      .presentation(presentationId)
      .then((value) => {
        setPresentation(value);
        setSelected(value.current_version_id);
      })
      .catch(() => setError("Не удалось загрузить презентацию"));
  }, [presentationId, reload]);

  useEffect(() => {
    if (!selected) return;
    api
      .previews(selected)
      .then((value) => setPreviews(value.urls))
      .catch(() => setPreviews([]));
  }, [selected]);

  async function download(version: VersionOut) {
    const link = await api.download(version.id);
    // Ссылка своего origin с атрибутом download: имя файла задаём сами (кириллица в
    // Content-Disposition понимается не всеми браузерами), файл отдаёт backend через BFF.
    const anchor = document.createElement("a");
    anchor.href = link.url;
    anchor.download = `${presentation?.title || "presentation"} v${version.version_no}.pptx`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  async function rollback(version: VersionOut) {
    setError(null);
    try {
      await api.rollback(presentationId, version.id);
      setReload((n) => n + 1);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Откат не удался");
    }
  }

  async function edit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    try {
      const job = await api.edit(presentationId, editText);
      setEditText("");
      onNewJob(job);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Не удалось отправить правку");
    }
  }

  if (!presentation) return error ? <p role="alert" className="error">{error}</p> : <p>Загрузка…</p>;
  const versions = [...(presentation.versions ?? [])].sort((a, b) => b.version_no - a.version_no);
  const current = versions.find((v) => v.id === selected);

  return (
    <section className="card" aria-label="Презентация">
      <h2>{presentation.title}</h2>
      {current && current.warnings.length > 0 && (
        <ul className="warnings" aria-label="Замечания">
          {current.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      <div className="gallery" aria-label="Слайды">
        {previews.map((url, index) => (
          // eslint-disable-next-line @next/next/no-img-element -- PNG от backend через BFF, не статика
          <img key={url} src={url} alt={`Слайд ${index + 1}`} loading="lazy" />
        ))}
        {previews.length === 0 && <p className="muted">Превью нет</p>}
      </div>
      <h3>Версии</h3>
      <ul className="versions">
        {versions.map((version) => (
          <li key={version.id} className={version.id === selected ? "selected" : undefined}>
            <button type="button" className="link" onClick={() => setSelected(version.id)}>
              Версия {version.version_no} · {version.slide_count} сл.
            </button>
            {version.id === presentation.current_version_id ? (
              <span className="badge">текущая</span>
            ) : (
              <button type="button" onClick={() => rollback(version)}>
                Откатить на эту
              </button>
            )}
            <button type="button" onClick={() => download(version)}>
              Скачать .pptx
            </button>
          </li>
        ))}
      </ul>
      <form onSubmit={edit} className="row" aria-label="Правка">
        <input
          value={editText}
          onChange={(e) => setEditText(e.target.value)}
          placeholder="Что изменить? Например: замени заголовок слайда 2"
          aria-label="Текст правки"
          required
        />
        <button type="submit">Изменить</button>
      </form>
      {error && <p role="alert" className="error">{error}</p>}
    </section>
  );
}
