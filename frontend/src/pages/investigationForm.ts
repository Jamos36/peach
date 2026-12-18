// Pure form logic for the single-source New Investigation form: UTC day ranges, validation against the approved
// scope, and the draft sent to the server. The server re-checks everything; these checks only save a round trip.
import type { AnalysisMode, Budgets, Interval, Scope, SingleSourceDraft } from "../api/client";

export const BUDGET_FIELDS = [
  { key: "max_rows", label: "Max rows", hint: "Rows read across the run. The run stops with partial results when reached." },
  { key: "max_queries_per_source", label: "Max queries per source", hint: "Source requests." },
  { key: "max_transfer_bytes_per_source", label: "Max transfer bytes per source", hint: "Bytes transferred from the source." },
  { key: "max_elapsed_seconds", label: "Max elapsed seconds", hint: "Wall-clock time." },
  { key: "max_tokens", label: "Max model tokens", hint: "Measured input and output tokens of every model call for the run." },
  { key: "max_model_requests", label: "Max model requests", hint: "Model requests for the run, every attempt counted." },
] as const satisfies readonly { key: keyof Budgets; label: string; hint: string }[];

export type BudgetKey = (typeof BUDGET_FIELDS)[number]["key"];

/** Coverage policies a launch may request (08B). "custom" is a site policy and is not offered here. */
export const ANALYSIS_MODES = [
  { id: "survey", label: "Survey", hint: "Daily aggregate counts where the source supports them; the cheapest pass." },
  { id: "deep", label: "Deep", hint: "Aggregate counts, then a detailed scan of days with activity." },
  { id: "exhaustive", label: "Exhaustive", hint: "A detailed scan of every day, whatever the counts." },
] as const satisfies readonly { id: AnalysisMode; label: string; hint: string }[];

export const emptyBudgets = (): Record<BudgetKey, string> => ({
  max_rows: "", max_queries_per_source: "", max_transfer_bytes_per_source: "", max_elapsed_seconds: "", max_tokens: "",
  max_model_requests: "",
});

export interface FormValues {
  caseId: string;
  scopeId: string;
  subjectId: string;
  sourceId: string;
  reason: string;
  /** First UTC day, YYYY-MM-DD (inclusive). */
  from: string;
  /** Last UTC day, YYYY-MM-DD (inclusive). */
  to: string;
  budgets: Record<BudgetKey, string>;
  test: boolean;
  /** "" keeps the single-source run (21B); otherwise the planner runs with this coverage policy. */
  analysisMode: "" | AnalysisMode;
}

export type Field = "caseId" | "scopeId" | "subjectId" | "sourceId" | "reason" | "from" | "to" | BudgetKey;
export type Errors = Partial<Record<Field, string>>;

export const emptyForm = (): FormValues => ({
  caseId: "", scopeId: "", subjectId: "", sourceId: "", reason: "", from: "", to: "",
  budgets: emptyBudgets(), test: true, analysisMode: "",
});

const DAY = /^\d{4}-\d{2}-\d{2}$/;
const SUBJECT = /^[A-Za-z0-9_.:@-]{1,128}$/;
const DAY_MS = 86_400_000;

function dayStart(day: string): number | null {
  if (!DAY.test(day)) return null;
  const t = Date.parse(`${day}T00:00:00Z`);
  return Number.isNaN(t) || new Date(t).toISOString().slice(0, 10) !== day ? null : t;
}

const iso = (ms: number) => new Date(ms).toISOString().replace(".000Z", "Z");

/** [from 00:00 UTC, day after `to` 00:00 UTC), or null when either day is missing or invalid or reversed. */
export function utcInterval(from: string, to: string): Interval | null {
  const a = dayStart(from), b = dayStart(to);
  if (a === null || b === null || b < a) return null;
  return { start: iso(a), end: iso(b + DAY_MS) };
}

export function dayCount(iv: Interval): number {
  return Math.round((Date.parse(iv.end) - Date.parse(iv.start)) / DAY_MS);
}

/** "2026-01-01 00:00 UTC". Always UTC; never the browser's zone. */
export function formatUtc(isoTime: string): string {
  return `${new Date(isoTime).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

function budgetValue(raw: string): number | null | "invalid" {
  const t = raw.trim();
  if (t === "") return null;
  return /^\d+$/.test(t) && Number.isSafeInteger(Number(t)) ? Number(t) : "invalid";
}

export function validate(v: FormValues, scope: Scope | undefined): Errors {
  const e: Errors = {};
  if (!v.caseId) e.caseId = "Choose a case.";
  if (!v.scopeId) e.scopeId = "Choose an approved scope.";
  else if (scope && scope.status !== "approved")
    e.scopeId = scope.status === "expired" ? "This scope has expired." : "This scope is not approved yet.";
  const subject = v.subjectId.trim();
  if (!subject) e.subjectId = "Enter one subject ID.";
  else if (!SUBJECT.test(subject)) e.subjectId = "Use one opaque ID: letters, digits and _ . : @ - only.";
  else if (scope && !scope.subject_ids.includes(subject)) e.subjectId = "This subject is not in the approved scope.";
  if (!v.sourceId) e.sourceId = "Choose a source.";
  else if (scope && !scope.source_ids.includes(v.sourceId)) e.sourceId = "This source is not in the approved scope.";
  if (!v.reason.trim()) e.reason = "State the reason for this review.";
  if (dayStart(v.from) === null) e.from = "Enter the first UTC day.";
  if (dayStart(v.to) === null) e.to = "Enter the last UTC day.";
  const iv = utcInterval(v.from, v.to);
  if (!e.from && !e.to && !iv) e.to = "The last day must not be before the first day.";
  if (iv && scope) {
    if (Date.parse(iv.start) < Date.parse(scope.interval.start)) e.from = `Starts before the approved scope (${formatUtc(scope.interval.start)}).`;
    if (Date.parse(iv.end) > Date.parse(scope.interval.end)) e.to = `Ends after the approved scope (${formatUtc(scope.interval.end)}, exclusive).`;
  }
  for (const b of BUDGET_FIELDS)
    if (budgetValue(v.budgets[b.key]) === "invalid") e[b.key] = "Enter a whole number of zero or more, or leave empty.";
  return e;
}

/** The draft for estimate and launch. Call only when validate() returned no errors. */
export function toDraft(v: FormValues): SingleSourceDraft {
  const budgets: Budgets = {};
  for (const b of BUDGET_FIELDS) {
    const n = budgetValue(v.budgets[b.key]);
    if (typeof n === "number") budgets[b.key] = n;
  }
  return {
    case_id: v.caseId, scope_id: v.scopeId, subject_id: v.subjectId.trim(), source_id: v.sourceId,
    reason: v.reason.trim(), interval: utcInterval(v.from, v.to)!, budgets, test: v.test,
    ...(v.analysisMode ? { analysis_mode: v.analysisMode } : {}),
  };
}
