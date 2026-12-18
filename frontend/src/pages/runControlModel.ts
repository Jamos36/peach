// Pure logic for run control (05C): honest action states, per-subject progress text and budget revision checks.
// Measured counts only: a total is shown only when the server measured it, never a percentage.
import type { BudgetRevisionRequest, BudgetsView, JobState, RunControl, SubjectProgress } from "../api/client";

export const REVISABLE = [
  { key: "max_rows", label: "Max rows", spent: "rows read across the run" },
  { key: "max_queries_per_source", label: "Max queries per source", spent: "source calls, per source" },
  { key: "max_transfer_bytes_per_source", label: "Max transfer bytes per source", spent: "measured result bytes, per source" },
  { key: "max_tokens", label: "Max model tokens", spent: "measured input and output tokens, every model call" },
  { key: "max_model_requests", label: "Max model requests", spent: "model requests, every attempt" },
] as const;

export type RevKey = (typeof REVISABLE)[number]["key"];
export type RevValues = Record<RevKey, string>;
export type RevErrors = Partial<Record<RevKey | "reason" | "form", string>>;

export const emptyRevision = (): RevValues => ({
  max_rows: "", max_queries_per_source: "", max_transfer_bytes_per_source: "", max_tokens: "", max_model_requests: "",
});

/** Highest measured spend for a budget; null when the run kind never counted it. */
export function spentFor(view: BudgetsView, key: RevKey): number | null {
  if (key === "max_rows") return view.rows_spent;
  if (key === "max_tokens") return view.tokens_spent ?? null;
  if (key === "max_model_requests") return view.model_requests_spent ?? null;
  const vals = view.sources.map((s) => (key === "max_queries_per_source" ? s.queries : s.transfer_bytes)).filter((v): v is number => v !== null);
  return vals.length ? Math.max(...vals) : null;
}

/** Mirrors the server rule: a limit may rise or be newly set, never fall, never below what is spent. */
export function validateRevision(view: BudgetsView, values: RevValues, reason: string):
  { errors: RevErrors; body: BudgetRevisionRequest | null } {
  const errors: RevErrors = {};
  const budgets: BudgetRevisionRequest["budgets"] = {};
  for (const { key } of REVISABLE) {
    const raw = values[key].trim();
    if (raw === "") continue;
    if (!/^\d+$/.test(raw) || !Number.isSafeInteger(Number(raw))) {
      errors[key] = "Enter a whole number of zero or more, or leave empty to keep the current limit.";
      continue;
    }
    const n = Number(raw);
    const current = view.current[key] ?? null;
    const spent = spentFor(view, key);
    if (current !== null && n < current) errors[key] = `A limit can only be raised (current ${current}).`;
    else if (spent !== null && n < spent) errors[key] = `Already spent ${spent}; a limit cannot be lower.`;
    else if (current !== n) budgets[key] = n;
  }
  if (!reason.trim()) errors.reason = "State why the budget changes.";
  if (Object.keys(errors).length === 0 && Object.keys(budgets).length === 0)
    errors.form = "No limit differs from the current one.";
  const ok = Object.keys(errors).length === 0;
  return { errors, body: ok ? { budgets, reason: reason.trim(), expected_revision: view.revision } : null };
}

export type Phase = "pause_pending" | "cancel_pending" | "idle";

/** A request is pending only while the job still runs: the worker has not acknowledged it yet. */
export function phase(c: Pick<RunControl, "state" | "pause_requested" | "cancel_requested">): Phase {
  if (c.state !== "running") return "idle";
  if (c.cancel_requested) return "cancel_pending";
  return c.pause_requested ? "pause_pending" : "idle";
}

export const CANCELLABLE: JobState[] = ["draft", "estimated", "queued", "running", "paused", "failed"];
export const RESUMABLE: JobState[] = ["paused", "partial", "failed"];

/** "2 of 5" when the total is measured, "2 of unknown" otherwise. */
export function windowsText(committed: number, total: number | null): string {
  return `${committed} of ${total === null ? "unknown" : total}`;
}

export const SUBJECT_STATE_TEXT: Record<SubjectProgress["state"], string> = {
  waiting: "Waiting", in_progress: "In progress", finished: "Finished", stopped: "Stopped",
};

/** Gaps known so far: committed windows not examined for the subject, plus windows never committed once the run stopped. */
export function gapCount(s: SubjectProgress): number {
  return s.windows_incomplete + (s.windows_not_committed ?? 0);
}
