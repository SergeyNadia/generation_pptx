"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { Composer } from "@/components/Composer";
import { JobView } from "@/components/JobView";
import { ApiError, api } from "@/lib/api";
import type { JobOut } from "@/lib/types";

export function Workspace() {
  const router = useRouter();
  const [user, setUser] = useState<string | null>(null);
  const [jobs, setJobs] = useState<JobOut[]>([]);
  const [current, setCurrent] = useState<JobOut | null>(null);

  const refresh = useCallback(async () => setJobs(await api.jobs()), []);

  useEffect(() => {
    api
      .me()
      .then((me) => {
        setUser(me.login);
        return refresh();
      })
      .catch((caught) => {
        if (caught instanceof ApiError && caught.status === 401) router.replace("/login");
      });
  }, [refresh, router]);

  function opened(job: JobOut) {
    setCurrent(job);
    void refresh();
  }

  async function logout() {
    await api.logout();
    router.replace("/login");
  }

  if (!user) return <p>Загрузка…</p>;
  return (
    <div className="layout">
      <aside className="sidebar" aria-label="История">
        <div className="row spread">
          <strong>{user}</strong>
          <button type="button" className="link" onClick={logout}>Выйти</button>
        </div>
        <button type="button" onClick={() => setCurrent(null)}>+ Новый запрос</button>
        <ul>
          {jobs.map((job) => (
            <li key={job.id}>
              <button
                type="button"
                className={current?.id === job.id ? "link selected" : "link"}
                onClick={() => setCurrent(job)}
              >
                {job.request_text.slice(0, 40) || "(файлы)"} · {job.status}
              </button>
            </li>
          ))}
        </ul>
      </aside>
      <main className="content">
        {current ? <JobView key={current.id} initial={current} onNewJob={opened} onStatus={() => void refresh()} /> : <Composer onCreated={opened} />}
      </main>
    </div>
  );
}
