// Coverage policy and exploration (08B) and reconciliation (09C) of one run, as the server reports them
// (argus.discovery.coverage, argus.discovery.exploration, argus.evaluation.reconcile). Counts, codes and dates only.
import { ApiError, request, type Interval } from "./client";
import type { ReviewView } from "./analysis";

const enc = encodeURIComponent;

// Coverage policy -------------------------------------------------------------------------------------------

export type StageName = "retrieval" | "normalization" | "features" | "baseline" | "change_detection" | "candidate_ranking"
  | "exploration_sampling" | "sequence_mining" | "semantic_retrieval" | "llm_review";

export interface StageAccount {
  stage: StageName;
  kind: "machine" | "review";
  declared: boolean;
  unit: string;
  state: "complete" | "partial" | "sampled" | "not_run" | "unavailable" | "not_declared";
  eligible: number | null;
  processed: number;
  sampled: number | null;
  sampling: { method: string; seed: number | null } | null;
  skipped: Record<string, number>;
  truncated: boolean;
  reason: string | null;
}

export interface ReviewCounts {
  label: "candidate" | "exploration";
  eligible: number | null;
  reviewed: number;
  not_complete: Record<string, number>;
  events_shown_to_model: number;
}

export interface CoverageReport {
  job_id: string;
  job_state: string;
  policy: { requested: string; version: string; detail: "aggregate" | "nonzero" | "all"; stages: StageName[];
            exploration: unknown; sequences: unknown; parameters_hash: string };
  policy_recorded: boolean;
  label: "exhaustive" | "partial";
  policy_complete: boolean;
  reasons: string[];
  sampled_stages: StageName[];
  stages: StageAccount[];
  machine: { events_eligible: number | null; events_processed: number; events_counted_by_aggregate: number;
             subject_days_eligible: number | null; subject_days_processed: number };
  model_review: ReviewCounts[];
}

// Exploration -----------------------------------------------------------------------------------------------

export interface ExplorationWindow {
  window_id: string;
  label: "exploration";
  subject_ref: string;
  source_id: string;
  period: Interval;
  stratum: string;
  events: number;
}

export interface ExplorationSample {
  job_id: string;
  method: string;
  seed: number;
  seed_source: "config" | "run_id";
  config: { max_windows: number; min_events: number; strata: unknown[]; review_max: number; seed: number | null };
  eligible: number;
  excluded_candidate: number;
  excluded_not_examined: number;
  excluded_below_min_events: number;
  strata: { stratum: string; eligible: number; sampled: number }[];
  windows: ExplorationWindow[];
}

export interface ExplorationView {
  job_id: string;
  state: "available" | "not_drawn" | "exploration_unset" | "config_unset";
  sample: ExplorationSample | null;
  windows: { window: ExplorationWindow; review: ReviewView }[];
}

// Reconciliation --------------------------------------------------------------------------------------------

export interface SourceSummary {
  source_id: string;
  subject_days: number;
  examined: number;
  omitted: number;
  omitted_by_cause: Record<string, number>;
  events_examined: number;
  examined_by_aggregate: number;
  rows_rejected: number | null;
  invalid_rows: number;
  queries_spent: number | null;
  queries_limit: number | null;
  transfer_bytes_spent: number | null;
  transfer_bytes_limit: number | null;
}

export interface OmittedPeriod {
  source_id: string | null;
  start: string;
  end: string;
  cause: string;
  code?: string | null;
  causes_by_source: Record<string, string>;
  subject_refs: string[];
}

export interface UnresolvedIdentities {
  state: "not_applicable" | "available" | "unknown";
  total: number | null;
  by_reason: Record<string, number>;
  subjects_affected: number | null;
  sources: { source_id: string; resolution: "direct" | "directory" | "unknown"; state: "not_applicable" | "available" | "unknown";
             reason?: string | null; excluded_aliases: Record<string, number>; subject_shortages: Record<string, number>;
             subjects_affected?: number | null }[];
  row_attribution: Record<string, number>;
}

export interface WindowDifference {
  source_id: string;
  start: string;
  end: string;
  aggregate_rows: number;
  detailed_events: number | null;
  detailed_complete: boolean;
  cause: string;
  code?: string | null;
}

export interface RunReconciliation {
  job_id: string;
  case_id: string;
  state: string;
  analysis_mode: string;
  interval: Interval;
  source_ids: string[];
  subject_ids: string[];
  coverage_state: "available" | "expired";
  subject_days: number;
  omitted_subject_days: number | null;
  complete_gap_subject_days: number | null;
  sources: SourceSummary[];
  omitted_periods: OmittedPeriod[];
  overlaps: { subject_days_multi_source: number; by_sources: Record<string, number> };
  unresolved_identities: UnresolvedIdentities;
  aggregate_vs_detailed_compared: number;
  aggregate_vs_detailed: WindowDifference[];
  needs_acknowledgement: boolean;
}

export interface CellView { state: string; events?: number | null; examined_by?: string | null; cause?: string | null; code?: string | null }

export interface Difference {
  source_id: string;
  subject_ref: string;
  start: string;
  end: string;
  kind: "count_mismatch" | "omitted_in_a" | "omitted_in_b" | "omitted_in_both";
  cause: string;
  delta?: number | null;
  a: CellView;
  b: CellView;
}

export interface Comparison {
  case_id: string;
  interval: Interval;
  source_ids: string[];
  subject_ids: string[];
  a: { job_id: string; state: string; analysis_mode: string; budgets: Record<string, unknown>; windows_committed: number };
  b: { job_id: string; state: string; analysis_mode: string; budgets: Record<string, unknown>; windows_committed: number };
  compared: number;
  matched: number;
  by_cause: Record<string, number>;
  by_kind: Record<string, number>;
  sources: { source_id: string; compared: number; matched: number; differences: number; by_cause: Record<string, number>;
             events_a: number; events_b: number }[];
  differences: Difference[];
  differences_total: number;
  truncated: boolean;
  omitted_periods_a: OmittedPeriod[];
  omitted_periods_b: OmittedPeriod[];
  unresolved_identities: UnresolvedIdentities;
}

/** A 409 from the comparison, with the fields the server listed as differing (never record values). */
export class CompareRefused extends ApiError {
  constructor(status: number, code: string, message: string, readonly differences: Record<string, unknown>[]) {
    super(status, code, message);
  }
}

/** GET /reconciliation/compare, keeping the error detail (`differences`) that the shared client drops. */
async function compare(a: string, b: string, limit: number, signal?: AbortSignal): Promise<Comparison> {
  const res = await fetch(`/api/v1/reconciliation/compare?a=${enc(a)}&b=${enc(b)}&limit=${limit}`, {
    method: "GET", headers: { Accept: "application/json" }, signal, credentials: "same-origin", cache: "no-store",
  });
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    throw new ApiError(res.status, `http_${res.status}`, `The server answered ${res.status} without an ARGUS response.`);
  }
  if (res.ok) return body as Comparison;
  const env = (body ?? {}) as { code?: string; message?: string; detail?: { differences?: unknown } };
  const diffs = Array.isArray(env.detail?.differences) ? env.detail!.differences as Record<string, unknown>[] : [];
  throw new CompareRefused(res.status, env.code ?? `http_${res.status}`, env.message ?? "request failed", diffs);
}

export const reconciliation = {
  coveragePolicy: (job: string, signal?: AbortSignal) =>
    request<CoverageReport>("GET", `/investigations/${enc(job)}/coverage-policy`, { signal }),
  exploration: (job: string, signal?: AbortSignal) =>
    request<ExplorationView>("GET", `/investigations/${enc(job)}/exploration`, { signal }),
  drawExploration: (job: string) => request<ExplorationView>("POST", `/investigations/${enc(job)}/exploration`),
  run: (job: string, signal?: AbortSignal) =>
    request<RunReconciliation>("GET", `/investigations/${enc(job)}/reconciliation`, { signal }),
  compare,
};
