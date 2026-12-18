// AI governance (12B). Types mirror backend/src/argus/api/aigov_routes.py and argus/aigov/{review,catalog}.py.
// States are shown exactly as the server returned them; nothing here derives a state from another.

import { request, type Interval } from "./client";
import type { EventRef } from "./analysis";

const enc = encodeURIComponent;

export type EvidenceStateName = "authorized" | "transferred" | "present" | "executed" | "remotely_invoked";
export type StateValue = "observed" | "not_observed" | "unknown";
export type IdentityKind = "user" | "service" | "delegated_agent" | "unresolved";
export type MatchBasis = "hash" | "route" | "name_version" | "name" | "ambiguous" | "unmatched" | "grant";
export type MatchStrength = "strong" | "weak" | "none";

export interface ModelRef {
  catalog_id: string | null;
  model: string | null;
  version: string | null;
  sha256: string | null;
  route: string | null;
}

export interface GrantRecord {
  principal: string;
  principal_kind: "subject" | "group";
  target_kind: "model" | "repository" | "route";
  target: string;
  effective_from: string;
  effective_to: string | null;
  authority: string;
}

export interface AIEvidence {
  state: EvidenceStateName;
  subject_id: string | null;
  identity_kind: IdentityKind | null;
  resolution_status: string;
  on_behalf_of: string[];
  model: ModelRef;
  observed: { sha256: string | null; model: string | null; version: string | null; route: string | null };
  match_basis: MatchBasis;
  match_strength: MatchStrength;
  hash_conflict: boolean;
  candidates: string[];
  category: string | null;
  device_ref: string | null;
  runtime: string | null;
  first_seen: string | null;
  last_seen: string | null;
  record_count: number | null;
  effective: Interval | null;
  provenance: {
    source_id: string | null;
    rule_id: string | null;
    observation_mapping: string | null;
    event_mapping_versions: string[];
    refs: EventRef[];
    refs_truncated: boolean;
    authority: string | null;
    grant: GrantRecord | null;
    via_group: string | null;
  };
}

export interface AISummary {
  subject_id: string;
  identity_kinds: IdentityKind[];
  model: ModelRef;
  states: Record<EvidenceStateName, StateValue>;
  basis: Record<EvidenceStateName, string>;
}

export interface AIReview {
  interval: Interval;
  catalog_version: string;
  observation_mapping: string;
  evidence: AIEvidence[];
  summaries: AISummary[];
  counts: { rows_in_scope: number; classified_rows: number; unclassified_rows: number; unresolved_rows: number };
}

export interface ReferenceStatus {
  record: "catalog" | "grant" | "delegation";
  state: "loaded" | "not_configured" | "unavailable" | "truncated";
  reason: string | null;
  mapping_version: string | null;
  loaded: number | null;
  rejected: Record<string, number>;
}

export interface SourceRead {
  source_id: string;
  state: "complete" | "truncated" | "unavailable";
  reason: string | null;
  rows: number;
  withheld: number;
}

export type ExplanationKind = "approved_local_development" | "approved_exception" | "other";

export interface Explanation {
  explanation_id: string;
  job_id: string;
  subject_id: string;
  model_key: string;
  model: ModelRef;
  kind: ExplanationKind;
  reference: string;
  note: string | null;
  author: string;
  created_at: string;
}

export interface SummaryRow {
  model_key: string;
  summary: AISummary;
}

export interface AigovView {
  job_id: string;
  state: "available" | "not_run" | "expired" | "config_unset";
  reason: string | null;
  computed_at: string | null;
  computed_by: string | null;
  stored: { review: AIReview; references: ReferenceStatus[]; reads: SourceRead[]; config_version: string } | null;
  summaries: SummaryRow[];
  explanations: Explanation[];
}

export interface CatalogEntry {
  catalog_id: string;
  model: string;
  version: string;
  sha256: string[];
  repository: string | null;
  routes: string[];
  approval_status: string;
  license: string | null;
  authority: string;
}

export interface CatalogView {
  state: "available" | "config_unset" | "unavailable" | "truncated";
  catalog_version: string | null;
  reference: ReferenceStatus | null;
  entries: CatalogEntry[];
}

export interface NewExplanation {
  subject_id: string;
  model_key: string;
  kind: ExplanationKind;
  reference: string;
  note?: string;
}

// ---- 12C: history, agent tool activity and AI timeline (context beside the evidence; never changes a state) ----

export type ExceptionState = "requested" | "approved" | "refused" | "withdrawn";
export type ExceptionStatus = "requested" | "refused" | "withdrawn" | "not_yet_effective" | "in_effect" | "expired";

export interface AigovException {
  exception_id: string;
  case_id: string;
  job_id: string;
  subject_id: string;
  model_key: string;
  model: ModelRef;
  reference: string;
  reason: string;
  effective_from: string;
  effective_to: string | null;
  state: ExceptionState;
  status: ExceptionStatus;
  overlaps_run: boolean | null;
  requested_by: string;
  requested_at: string;
  decided_by: string | null;
  decided_at: string | null;
  decision_note: string | null;
}

export interface NewException {
  subject_id: string;
  model_key: string;
  reference: string;
  reason: string;
  effective_from: string;
  effective_to?: string | null;
}

export interface ProvenanceChange {
  catalog_id: string;
  field: "entry" | "sha256" | "repository" | "license" | "approval_status" | "model" | "version" | "routes" | "authority";
  before: string | null;
  after: string | null;
  from_version: string;
  to_version: string;
  from_digest: string;
  to_digest: string;
  from_loaded_at: string;
  to_loaded_at: string;
}

export interface HistoryView {
  job_id: string;
  state: AigovView["state"];
  reason: string | null;
  exceptions: AigovException[];
  provenance: {
    state: "available" | "no_review" | "not_recorded";
    catalog_ids: string[];
    snapshots: { digest: string; version: string; first_loaded_at: string; used_by_review: boolean }[];
    changes: ProvenanceChange[];
  };
  statement: string;
}

export interface ToolActivity {
  subject_id: string | null;
  identity_kind: IdentityKind;
  resolution_status: string;
  on_behalf_of: string[];
  tool_category: string;
  tool: string | null;
  tool_truncated: boolean;
  first_seen: string;
  last_seen: string;
  record_count: number;
  provenance: AIEvidence["provenance"];
}

export interface AgentRollup {
  subject_id: string | null;
  identity_kind: IdentityKind;
  on_behalf_of: string[];
  categories: { tool_category: string; record_count: number }[];
  record_count: number;
  first_seen: string;
  last_seen: string;
}

export interface AgentActivityView {
  job_id: string;
  state: AigovView["state"] | "not_computed";
  reason: string | null;
  activity: {
    interval: Interval;
    observation_mapping: string;
    sources: string[];
    rules_configured: boolean;
    rows_in_scope: number;
    tool_rows: number;
    items: ToolActivity[];
    agents: AgentRollup[];
  } | null;
  reads: SourceRead[];
  statement: string;
}

export type Stage = "transferred" | "present" | "executed" | "remotely_invoked";

export interface TimelineEntry {
  stage: EvidenceStateName;
  at: string;
  until: string;
  identity_kind: IdentityKind | null;
  on_behalf_of: string[];
  record_count: number | null;
  source_id: string | null;
  rule_id: string | null;
  match_basis: MatchBasis;
  device_ref: string | null;
  runtime: string | null;
  refs: EventRef[];
  refs_truncated: boolean;
}

export interface AITimeline {
  subject_id: string;
  model: ModelRef;
  interval: Interval;
  authorized: StateValue;
  authorized_basis: string;
  grants: { effective: Interval; authority: string | null; via_group: string | null }[];
  stages: { stage: Stage; value: StateValue; basis: string; first_seen: string | null; last_seen: string | null;
            record_count: number | null; sources: string[] }[];
  entries: TimelineEntry[];
  order: Stage[];
  order_note: "listed_order" | "differs_from_listed_order" | "one_stage" | "no_stage_observed";
  gaps: { stage: Stage; value: "not_observed" | "unknown"; basis: string }[];
  statement: string;
}

export interface LinkContext {
  link: { link_id: string; order: "preceded" | "indeterminate"; strength: string; delta_seconds: number; explanation: string };
  earlier: { obs_id: string; at: string; source_ids: string[]; refs: EventRef[] };
  later: { obs_id: string; at: string; source_ids: string[]; refs: EventRef[] };
}

export interface TimelineView {
  job_id: string;
  state: AigovView["state"];
  reason: string | null;
  model_key: string;
  timeline: AITimeline | null;
  reads: SourceRead[];
  exceptions: AigovException[];
  explanations: Explanation[];
  correlation: { state: "available" | "module_unavailable"; links: LinkContext[] } | null;
  summaries: { state: "available" | "module_unavailable";
               items: { summary_id: string; level: string; period: Interval; complete: boolean; events: number | null; unavailable: string[] }[] } | null;
}

export const aigov = {
  catalog: (signal?: AbortSignal) => request<CatalogView>("GET", "/ai-governance/catalog", { signal }),
  view: (job: string, signal?: AbortSignal) => request<AigovView>("GET", `/investigations/${enc(job)}/ai-governance`, { signal }),
  /** Reads the run's sources live inside its frozen scope; replaces the stored review. */
  run: (job: string) => request<AigovView>("POST", `/investigations/${enc(job)}/ai-governance`),
  explain: (job: string, body: NewExplanation) =>
    request<Explanation>("POST", `/investigations/${enc(job)}/ai-governance/explanations`, { body }),
  history: (job: string, signal?: AbortSignal) =>
    request<HistoryView>("GET", `/investigations/${enc(job)}/ai-governance/history`, { signal }),
  requestException: (job: string, body: NewException) =>
    request<AigovException>("POST", `/investigations/${enc(job)}/ai-governance/exceptions`, { body }),
  /** Approvers only (aigov.exceptions.approve): requests awaiting a decision that someone else made. 403 otherwise. */
  pendingExceptions: (signal?: AbortSignal) => request<AigovException[]>("GET", "/ai-governance/exceptions/pending", { signal }),
  decideException: (id: string, decision: "approve" | "refuse", note: string | null) =>
    request<AigovException>("POST", `/ai-governance/exceptions/${enc(id)}/${decision}`, { body: { note } }),
  agentActivity: (job: string, signal?: AbortSignal) =>
    request<AgentActivityView>("GET", `/investigations/${enc(job)}/ai-governance/agent-activity`, { signal }),
  timeline: (job: string, subject: string, modelKey: string, signal?: AbortSignal) =>
    request<TimelineView>("GET", `/investigations/${enc(job)}/ai-governance/ai-timeline?subject=${enc(subject)}&model=${enc(modelKey)}`, { signal }),
};
