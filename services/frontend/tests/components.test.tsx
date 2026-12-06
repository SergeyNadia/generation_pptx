import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Composer } from "../components/Composer";
import { JobView } from "../components/JobView";
import { ApiError, describeJobError } from "../lib/api";
import type { JobOut } from "../lib/types";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));

afterEach(cleanup);

function job(overrides: Partial<JobOut> = {}): JobOut {
  return {
    id: "j1",
    status: "running",
    scenario: "generate",
    outcome: "generate",
    question: null,
    error: null,
    request_text: "Презентация про чай",
    presentation_id: null,
    engine: "graph",
    cost_usd: "0",
    tokens_in: 0,
    tokens_out: 0,
    created_at: "2026-12-06T00:00:00Z",
    updated_at: "2026-12-06T00:00:00Z",
    ...overrides,
  };
}

class FakeEventSource {
  static last: FakeEventSource | null = null;
  listeners: Record<string, ((event: MessageEvent<string>) => void)[]> = {};
  onerror: (() => void) | null = null;
  closed = false;
  constructor(public url: string) {
    FakeEventSource.last = this;
  }
  addEventListener(name: string, handler: (event: MessageEvent<string>) => void) {
    (this.listeners[name] ??= []).push(handler);
  }
  emit(name: string, data: unknown) {
    for (const handler of this.listeners[name] ?? []) handler({ data: JSON.stringify(data) } as MessageEvent<string>);
  }
  close() {
    this.closed = true;
  }
}

describe("describeJobError", () => {
  it("переводит код ошибки задачи в понятный текст", () => {
    expect(describeJobError("budget_exceeded: бюджет 0.20 USD исчерпан")).toBe(
      "Исчерпан бюджет запроса: бюджет 0.20 USD исчерпан",
    );
    expect(describeJobError("something_new: x")).toBe("something_new: x");
    expect(describeJobError(null)).toBeNull();
  });
});

describe("Composer", () => {
  it("отправляет текст, файлы и режим, показывает прогресс", async () => {
    const created = vi.fn();
    const submit = vi.fn(async (_t: string, _f: File[], _e: string, progress: (x: number) => void) => {
      progress(0.5);
      return job();
    });
    render(<Composer onCreated={created} submit={submit} />);
    fireEvent.change(screen.getByLabelText("Текст запроса"), { target: { value: "Про чай на 3 слайда" } });
    const file = new File(["%PDF-1.7"], "отчёт.pdf", { type: "application/pdf" });
    fireEvent.change(screen.getByLabelText("Файлы"), { target: { files: [file] } });
    fireEvent.change(screen.getByLabelText("Режим"), { target: { value: "agent" } });
    fireEvent.click(screen.getByText("Отправить"));
    await waitFor(() => expect(created).toHaveBeenCalled());
    const [text, files, engine] = submit.mock.calls[0]!;
    expect(text).toBe("Про чай на 3 слайда");
    expect(files.map((f: File) => f.name)).toEqual(["отчёт.pdf"]);
    expect(engine).toBe("agent");
  });

  it("показывает отказ Security Gate по файлам", async () => {
    const submit = vi.fn(async () => {
      throw new ApiError(422, "gate_rejected", "Файлы не прошли проверку безопасности", ["eicar.pdf: заражён"]);
    });
    render(<Composer onCreated={vi.fn()} submit={submit} />);
    fireEvent.click(screen.getByText("Отправить"));
    expect(await screen.findByText("Файлы не прошли проверку безопасности")).toBeTruthy();
    expect(screen.getByText("eicar.pdf: заражён")).toBeTruthy();
  });

  it("не принимает больше 10 файлов", () => {
    render(<Composer onCreated={vi.fn()} submit={vi.fn()} />);
    const files = Array.from({ length: 11 }, (_, i) => new File(["x"], `f${i}.pdf`));
    fireEvent.change(screen.getByLabelText("Файлы"), { target: { files } });
    expect(screen.getByRole("alert").textContent).toContain("Не больше 10 файлов");
  });
});

describe("JobView", () => {
  it("обновляет статус по SSE и закрывает поток в конце", async () => {
    vi.stubGlobal("EventSource", FakeEventSource);
    render(<JobView initial={job()} onNewJob={vi.fn()} />);
    expect(screen.getByTestId("job-status").textContent).toBe("выполняется");
    const source = FakeEventSource.last!;
    expect(source.url).toBe("/api/backend/jobs/j1/events");
    act(() => source.emit("status", job({ status: "failed", error: "budget_exceeded: исчерпан" })));
    expect(screen.getByTestId("job-status").textContent).toBe("ошибка");
    expect(screen.getByRole("alert").textContent).toContain("Исчерпан бюджет запроса");
    expect(source.closed).toBe(true);
  });

  it("на вопрос pdf/html предлагает выбор", () => {
    vi.stubGlobal("EventSource", FakeEventSource);
    render(
      <JobView
        initial={job({ status: "needs_input", outcome: "ask_pdf_html", question: "Это презентация или источник?" })}
        onNewJob={vi.fn()}
      />,
    );
    expect(screen.getByText("Это презентация или источник?")).toBeTruthy();
    expect(screen.getByText("Это источник данных")).toBeTruthy();
    expect(screen.getByText("Пересобрать в .pptx")).toBeTruthy();
  });

  it("показывает причины отказа Quality Gate по документам", () => {
    vi.stubGlobal("EventSource", FakeEventSource);
    const documents = [
      {
        id: "d1",
        filename: "Bericht.pdf",
        media_type: "application/pdf",
        size_bytes: 1,
        status: "rejected",
        reject_reason: "language",
        reject_message: "язык документа не поддерживается",
        language: "other",
      },
    ];
    render(<JobView initial={job({ documents })} onNewJob={vi.fn()} />);
    expect(screen.getByText(/язык документа не поддерживается/)).toBeTruthy();
  });
});
