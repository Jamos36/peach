// Timeline, analytics, discovery and findings (10A). Types mirror backend/src/argus/api/{timeline_routes,
// analytics_routes,discovery_routes,runs}.py, argus/analytics/records.py, argus/discovery/candidates.py,
// argus/inference/scoped.py and argus/contracts/finding.py. Null is unknown, never zero.

import { request, type EventPage, type EventRow, type Interval, type JobState, type SourceLink } from "./client";

const enc = encodeURIComponent;
const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });

export interface TimelineDay {
  source_id: string;
  day: string; // YYYY-MM-DD (UTC)
  state: "examined" | "incomplete" | "partly_committed" | "not_committed";
  events: number | null;
  examined_by: "aggregate" | "detailed" | "mixed" | null;
  detailed_fallback: boolean | null;
  truncated: boolean | null;
  subjects_incomplete: number | null;
  invalid_rows: number | null;
  count_note: "window_spans_days" | null;
}

export interface TimelineView {
  job_id: string;
  state: "available" | "expired";
  interval: Interval;
  source_ids: string[];
  days: TimelineDay[];
}

export interface CleanupView {
  job_id: string;
  job_state: JobState;
  ended: boolean;
  checked_at: string;
  scratch: { state: "present" | "absent"; bytes: number | null };
  derived: { table: string; rows: number; without_expiry: number; earliest_expiry: string | null; latest_expiry: string | null }[];
  findings: number;
}

export type AnalyticsState = "available" | "expired" | "not_run" | "config_unset" | "failed" | "changes_unset";
export type Label = "scored" | "flat_baseline" | "limited_support" | "cold_start" | "excluded_gap" | "unavailable";
export type Hint = "activity_change" | "telemetry_change" | "access_change_context" | "undetermined";

export interface AnalyticsRun {
  status: string;
  reason?: string | null;
}

export interface ContextEntry {
  kind: "access_change" | "telemetry_change" | "workload";
  type: string;
  at: string;
  until: string | null;
  source_id: string | null;
  subject_ref: string | null;
  detail: string | null;
  authority: string;
}

export interface Deviation {
  source_ids: string[];
  subject_ref: string;
  period: Interval;
  feature: string;
  key: string | null;
  unit: string | null;
  value: number | null;
  robust_z: number | null;
  abs_change: number | null;
  label: Label;
  reason: string | null;
  note: string | null;
  baseline: { support: number; median: number | null; mad: number | null; comparator?: string | null } | null;
  context: ContextEntry[];
  classification_hint: Hint | null;
  hint_reasons: string[];
}

export interface DeviationsView {
  job_id: string;
  state: Exclude<AnalyticsState, "changes_unset">;
  run: AnalyticsRun | null;
  total: number;
  deviations: Deviation[];
}

export interface ChangePoint {
  source_id: string;
  subject_ref: string;
  feature: string;
  key: string | null;
  day: string;
  abs_change: number;
  effect: number | null;
  gap_days_between: number;
  support_labels: string[];
  context: ContextEntry[];
  classification_hint: Hint;
  hint_reasons: string[];
}

export interface ChangesView {
  job_id: string;
  state: AnalyticsState;
  run: AnalyticsRun | null;
  total: number;
  changes: ChangePoint[];
}

export interface EventRef {
  source_id: string;
  source_event_id: string | null;
  raw_locator: string | null;
}

export type ClaimVerification = "unchecked" | "supported" | "unresolved" | "analyst_accepted";

export interface Claim {
  text: string;
  kind: "observed" | "hypothesis" | "analyst_note";
  event_refs: EventRef[];
  // 08C: label from a challenge or an analyst decision (absent on older servers: unchecked).
  verification?: ClaimVerification;
  verification_reason?: string | null;
}

export interface RemovedClaim {
  claim: Claim;
  by: "challenge" | "analyst";
  reason: string;
  record_id: string;
  at: string;
}

export interface Signal {
  day: string;
  source_id: string;
  feature: string;
  key: string | null;
  label: Label;
  value: number | null;
  baseline_median: number | null;
  support: number | null;
  robust_z: number | null;
  abs_change: number | null;
}

export interface Candidate {
  candidate_id: string;
  job_id: string;
  rank: number;
  subject_ref: string;
  period: Interval;
  basis: "isolated_deviation" | "single_source" | "corroborated";
  isolated: boolean;
  magnitude: { robust_z: number | null; z_signal: Signal | null; abs_signal: Signal | null };
  persistence: { deviating_days: number; span_days: number; longest_run_days: number };
  corroboration: { independent_sources: number; lineages: string[]; sources: string[]; features: string[]; change_points: number };
  coverage: { state: "complete" | "gaps"; gap_days: { source_id: string; day: string; reason: string | null }[] };
  signals: Signal[];
  change_points: { day: string; source_id: string; feature: string; key: string | null; abs_change: number; effect: number | null; hint: string }[];
}

export interface ModelProvenance {
  provider: string;
  model: string;
  route: string | null;
  prompt_version: string | null;
  produced_at: string;
}

export interface FindingDraft {
  run_id: string;
  period: Interval;
  claims: { claim: Claim; count_check: "matched" | "unknown" | "none" }[];
  unverified: { claim: Claim; reason: string }[];
  uncertainty: string;
  alternative_explanations: string[];
  missing_evidence: string[];
  event_refs: EventRef[];
  scope_violations: { tool: string; code: string }[];
  events_retrieved: number;
  model_provenance: ModelProvenance;
}

export interface ReviewView {
  state: "not_requested" | "outside_review_bound" | "unavailable" | "failed" | "complete";
  reason: string | null;
  draft: FindingDraft | null;
  reviewed_at: string | null;
}

export interface CandidateView {
  candidate: Candidate;
  review: ReviewView;
  publishable: false;
  publication_block: string;
}

export interface CandidatesView {
  job_id: string;
  state: "available" | "expired" | "not_run" | "config_unset" | "failed";
  review: { available: boolean; reason: string | null; top_k: number } | null;
  candidates: CandidateView[];
}

export type Level = "low" | "medium" | "high";
export type DispositionState = "pending" | "confirmed" | "rejected" | "needs_context" | "benign_explained";

export interface NewFinding {
  candidate_id: string;
  reason: string;
  claims: number[];
  evidence: EventRef[];
  disposition: DispositionState;
  uncertainty?: string;
  severity?: Level;
  evidence_confidence?: Level;
  novelty?: Level;
}

export interface Finding {
  finding_id: string;
  version: number;
  run_id: string;
  subject_ref: string | null;
  period: Interval;
  claims: Claim[];
  event_refs: EventRef[];
  comparison: { method: string; description: string | null } | null;
  uncertainty: string;
  contrary_evidence: Claim[];
  missing_evidence: string[];
  disposition: { state: DispositionState; analyst: string | null; decided_at: string | null; reason: string | null };
  model_provenance: ModelProvenance | null;
  severity: Level | null;
  evidence_confidence: Level | null;
  novelty: Level | null;
}

/** 21B: basis of a finding kept from analyst-selected evidence without a ranked window. No statistic is attached. */
export interface AnalystSelection {
  kind: "analyst_selection";
  job_id: string;
  subject_ref: string;
  period: Interval;
  source_ids: string[];
}

/** 21B: keep a finding from analyst-selected events of a day or period without a ranked window. */
export interface NewSelectionFinding extends Omit<NewFinding, "candidate_id" | "claims"> {
  subject_ref: string;
  period: Interval;
}

export interface FindingView {
  finding: Finding;
  case_id: string;
  job_id: string;
  candidate_id: string; // the candidate id, or "analyst_selection" (21B)
  basis: Candidate | AnalystSelection;
  review_state: string;
  created_by: string;
  created_at: string;
  expires_at: string | null;
  latest_version: number;
  removed_claims?: RemovedClaim[]; // 08C: claims taken out by a challenge or an analyst
  publishable: false;
  publication_block: string;
}

export type EvidenceStatus = "found" | "preserved" | "expired" | "unauthorized" | "not_found" | "unavailable";

export interface RefEvidence {
  ref: EventRef;
  claims: number[];
  status: EvidenceStatus; // preserved: the live lookup failed (reason) but a preserved excerpt exists
  reason: string | null;
  evidence_id?: string | null; // preserved: the excerpt
  link: SourceLink | null;
  event: EventRow | null;
}

export interface EvidenceTrail {
  finding_id: string;
  version: number;
  job_id: string;
  total: number;
  offset: number;
  items: RefEvidence[];
}

export interface EvidenceView {
  job_id: string;
  status: EvidenceStatus;
  reason: string | null;
  event: EventRow | null;
  link: SourceLink;
}


// 10B: summaries (09B, argus/correlation/summaries.py), before/after comparison (06B), correlation (09A) and
// timeline annotations (argus/api/annotations_routes.py).

export interface SummarySourceCount {
  source_id: string;
  events: number | null; // null: unknown for this period (reason)
  reason: string | null; // not_committed | window_spans_period | no_subject_detail | <state>[:<reason>]
  windows: number;
  windows_examined: number;
}

export interface SummaryWindow {
  source_id: string;
  start: string;
  end: string;
  state: string; // coverage state, no_subject_detail or not_committed
  events: number | null;
  reason: string | null;
  available: boolean;
  unavailable_reason: string | null;
}

export interface SummaryFlag {
  kind: "deviation" | "change_point" | "candidate";
  ref: string | null;
  source_id: string | null;
  day: string;
  feature: string | null;
  key: string | null;
  label: string | null;
  robust_z: number | null;
  abs_change: number | null;
}

export interface Summary {
  summary_id: string;
  level: "session" | "daily" | "monthly" | "window";
  subject_ref: string;
  period: Interval;
  events: number | null;
  events_read?: number | null;
  complete: boolean;
  sources: SummarySourceCount[];
  flags: SummaryFlag[];
  windows: SummaryWindow[];
  unavailable: { source_id: string | null; reason: string }[];
}

export interface SummariesView {
  job_id: string;
  state: "available" | "expired" | "config_unset";
  reason: string | null;
  level: "session" | "daily" | "monthly";
  window: Interval | null;
  window_clipped: boolean;
  total: number;
  offset: number;
  summaries: Summary[];
  statement: string;
}

export interface SubjectComparisonView {
  job_id: string;
  state: "available" | "expired" | "config_unset";
  reason: string | null;
  window: Interval;
  window_clipped: boolean;
  subjects: { subject_ref: string; rollup: Summary; periods: Summary[] }[];
}

export interface WindowStats {
  period: Interval;
  n: number;
  median: number | null;
  mad: number | null;
  days: string[];
  values: number[];
  gaps: { day: string; reason: string }[];
  covered_share: number;
}

export interface BeforeAfterView {
  job_id: string;
  state: AnalyticsState;
  run: AnalyticsRun | null;
  comparison: {
    source_id: string; subject_ref: string; feature: string; key: string | null; anchor: string;
    before: WindowStats; after: WindowStats; abs_change: number | null; effect: number | null; comparator: string;
  } | null;
}

export interface ChainObservation {
  obs_id: string;
  refs: EventRef[];
  source_ids: string[];
  at: string;
  precision_seconds: number;
  subject_id: string | null;
}

export interface CorrelationView {
  job_id: string;
  state: "available" | "expired" | "config_unset";
  reason: string | null;
  stored: boolean;
  correlation: {
    window: Interval;
    window_clipped: boolean;
    chains: { chain_id: string; observations: ChainObservation[]; links: { link_id: string; explanation: string; order: string; strength: string }[]; span: Interval; independent_lineages: number }[];
    statement: string;
  } | null;
}

export interface Annotation {
  annotation_id: string;
  job_id: string;
  kind: "analyst_note";
  subject_ref: string | null;
  source_id: string | null;
  start: string;
  end: string | null;
  text: string;
  author: string;
  author_name: string | null;
  created_at: string;
  updated_at: string;
  version: number;
}

export interface AnnotationsView {
  job_id: string;
  total: number;
  annotations: Annotation[];
}

export interface NewAnnotation {
  text: string;
  start: string;
  end?: string | null;
  subject_ref?: string | null;
  source_id?: string | null;
}

function qs(params: Record<string, string | undefined | null>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const analysis = {
  timeline: (job: string, signal?: AbortSignal) => get<TimelineView>(`/investigations/${enc(job)}/timeline`, signal),
  cleanup: (job: string, signal?: AbortSignal) => get<CleanupView>(`/investigations/${enc(job)}/cleanup`, signal),
  deviations: (job: string, signal?: AbortSignal) => get<DeviationsView>(`/investigations/${enc(job)}/deviations`, signal),
  changes: (job: string, signal?: AbortSignal) => get<ChangesView>(`/investigations/${enc(job)}/changes`, signal),
  candidates: (job: string, signal?: AbortSignal) => get<CandidatesView>(`/investigations/${enc(job)}/candidates`, signal),
  review: (job: string, cid: string) =>
    request<ReviewView>("POST", `/investigations/${enc(job)}/candidates/${enc(cid)}/review`),
  /** Repeating `key` with the same body returns the same finding. */
  keepSelectionFinding: (job: string, body: NewSelectionFinding, key: string) =>
    request<FindingView>("POST", `/investigations/${enc(job)}/findings/selection`, { body, headers: { "Idempotency-Key": key } }),
  keepFinding: (job: string, body: NewFinding, key: string) =>
    request<FindingView>("POST", `/investigations/${enc(job)}/findings`, { body, headers: { "Idempotency-Key": key } }),
  /** One page read live from the source, within the run's frozen scope; `window` is one UTC day. */
  events: (job: string, q: { source?: string; window?: string; cursor?: string; limit?: number }, signal?: AbortSignal) =>
    get<EventPage>(`/investigations/${enc(job)}/events${qs({ source: q.source, window: q.window, cursor: q.cursor, limit: q.limit ? String(q.limit) : undefined })}`, signal),
  evidence: (job: string, ref: EventRef, signal?: AbortSignal) =>
    get<EvidenceView>(`/investigations/${enc(job)}/evidence${qs({ source: ref.source_id, locator: ref.raw_locator, event_id: ref.source_event_id })}`, signal),
  finding: (fid: string, signal?: AbortSignal) => get<FindingView>(`/findings/${enc(fid)}`, signal),
  findingVersions: (fid: string, signal?: AbortSignal) => get<FindingView[]>(`/findings/${enc(fid)}/versions`, signal),
  findingEvidence: (fid: string, signal?: AbortSignal) => get<EvidenceTrail>(`/findings/${enc(fid)}/evidence`, signal),
  caseFindings: (caseId: string, signal?: AbortSignal) => get<FindingView[]>(`/cases/${enc(caseId)}/findings`, signal),
  summaries: (job: string, q: { level: "daily" | "monthly"; subject?: string; from?: string; to?: string }, signal?: AbortSignal) =>
    get<SummariesView>(`/investigations/${enc(job)}/summaries${qs({ level: q.level, subject: q.subject, from: q.from, to: q.to })}`, signal),
  compareSubjects: (job: string, body: { subjects: string[]; level: "daily" | "monthly"; window?: Interval }) =>
    request<SubjectComparisonView>("POST", `/investigations/${enc(job)}/compare-subjects`, { body: { ...body, narrative: false } }),
  compare: (job: string, q: { feature: string; key?: string | null; subject: string; source: string; anchor: string; before: number; after: number }, signal?: AbortSignal) =>
    get<BeforeAfterView>(`/investigations/${enc(job)}/compare${qs({ feature: q.feature, key: q.key, subject: q.subject, source: q.source, anchor: q.anchor, before: String(q.before), after: String(q.after) })}`, signal),
  correlation: (job: string, ref: EventRef, before: number, after: number, signal?: AbortSignal) =>
    get<CorrelationView>(`/investigations/${enc(job)}/correlation${qs({ anchor: "event", source: ref.source_id, event_id: ref.source_event_id, locator: ref.raw_locator, before: String(before), after: String(after) })}`, signal),
  annotations: (job: string, q: { subject?: string; from?: string; to?: string }, signal?: AbortSignal) =>
    get<AnnotationsView>(`/investigations/${enc(job)}/annotations${qs(q)}`, signal),
  addAnnotation: (job: string, body: NewAnnotation) => request<Annotation>("POST", `/investigations/${enc(job)}/annotations`, { body }),
  editAnnotation: (job: string, id: string, text: string, expected_version: number) =>
    request<Annotation>("PATCH", `/investigations/${enc(job)}/annotations/${enc(id)}`, { body: { text, expected_version } }),
  deleteAnnotation: (job: string, id: string) => request<void>("DELETE", `/investigations/${enc(job)}/annotations/${enc(id)}`),
};

/** Source deep links are shown as anchors only for http(s); anything else stays inert text. Never fetched. */
export function safeHttpUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.href : null;
  } catch {
    return null;
  }
}
