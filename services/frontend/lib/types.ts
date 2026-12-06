/** Ответы backend API (см. services/backend/app/api/models.py). */

export type DocumentOut = {
  id: string;
  filename: string;
  media_type: string;
  size_bytes: number;
  status: string;
  reject_reason: string | null;
  reject_message: string | null;
  language: string | null;
};

export type JobStatus = "queued" | "running" | "needs_input" | "succeeded" | "failed" | "cancelled";

export type JobOut = {
  id: string;
  status: JobStatus;
  scenario: string | null;
  outcome: string | null;
  question: string | null;
  error: string | null;
  request_text: string;
  presentation_id: string | null;
  engine: string;
  cost_usd: string;
  tokens_in: number;
  tokens_out: number;
  created_at: string;
  updated_at: string;
  documents?: DocumentOut[] | null;
};

export type VersionOut = {
  id: string;
  version_no: number;
  parent_version_id: string | null;
  slide_count: number;
  created_at: string;
  is_current: boolean;
  preview_count: number;
  warnings: string[];
};

export type PresentationOut = {
  id: string;
  title: string;
  current_version_id: string | null;
  created_at: string;
  updated_at: string;
  versions?: VersionOut[] | null;
};

export type ErrorOut = {
  code?: string;
  message?: string;
  detail?: unknown;
  details?: { filename: string | null; code: string; message: string }[];
};

export const TERMINAL: ReadonlySet<JobStatus> = new Set(["succeeded", "failed", "cancelled"]);
