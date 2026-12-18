// Framework coverage matrices (13C). Types mirror backend/src/argus/frameworks/matrix.py and
// backend/src/argus/api/frameworks_matrix_routes.py. Each dimension is the server's value; the page never combines
// them or derives one from another.

import { request } from "./client";

const enc = encodeURIComponent;

export type FrameworkName = "attack" | "atlas";
export type AvailabilityState = "available" | "degraded" | "unknown" | "unavailable";

export interface SnapshotRef {
  framework: FrameworkName;
  version: string;
  sha256: string;
}

export interface FrameworkVersions {
  active: SnapshotRef | null;
  versions: SnapshotRef[];
}

export interface Availability {
  state: AvailabilityState;
  reason: string | null;
  required_any_of: string[];
  uncovered: string[];
  sources: Partial<Record<AvailabilityState, number>>;
}

export interface Implementation {
  state: "approved" | "unapproved" | "none" | "unknown";
  reason: string | null;
  counts: Record<string, number>;
}

export interface Validation {
  state: "validated" | "not_validated" | "no_detection_rules" | "unknown";
  reason: string | null;
  replays: number | null;
  shadow_runs: number | null;
}

export interface Observation {
  findings: number;
  cases: number;
}

export interface Confirmation {
  accepted: number;
  rejected: number;
  pending: number;
}

export interface Cell {
  external_id: string;
  name: string;
  kind: "technique" | "subtechnique";
  parent: string | null;
  tactics: string[];
  availability: Availability;
  implementation: Implementation;
  validation: Validation;
  observation: Observation;
  confirmation: Confirmation;
}

export interface TacticColumn {
  external_id: string | null;
  name: string;
  techniques: string[];
}

export interface Unmatched {
  external_id: string;
  retired: string | null;
  rules: number;
  findings: number;
}

export interface Matrix {
  snapshot: SnapshotRef;
  active: boolean;
  coverage_config: "configured" | "config_unset";
  rules_dimensions: "available" | "module_unavailable" | "permission_missing";
  tactics: TacticColumn[];
  cells: Cell[];
  unmatched: Unmatched[];
}

export interface SourceAvailability {
  source_id: string;
  name: string | null;
  kind: string | null;
  state: AvailabilityState;
  reason: string | null;
  module_status: string | null;
  last_success_at: string | null;
  last_failure_at: string | null;
  last_failure_code: string | null;
  observations: string[];
}

export interface RuleRef {
  kind: "mapping_rule" | "detection_rule";
  rule_id: string;
  revision: number | null;
  name: string;
  state: "approved" | "unapproved" | "draft" | "proposed" | "approved_for_shadow";
}

export interface RuleValidation {
  rule_id: string;
  revision: number;
  replay_ids: string[];
  replays_unevaluated: number;
  shadow_runs: number;
  shadow_inputs_unavailable: number;
  shadow_match_days: number;
}

export interface FindingMappingRef {
  finding_id: string;
  version: number;
  case_id: string;
  decision: string;
  catalog_version: string;
  catalog_sha256: string | null;
  snapshot_matches: boolean;
  source: string | null;
  decided_at: string | null;
}

export interface CellDetail {
  snapshot: SnapshotRef;
  cell: Cell;
  description: string;
  sources: SourceAvailability[];
  rules: RuleRef[];
  validation: RuleValidation[];
  findings: FindingMappingRef[];
}

const q = (version: string | null) => (version ? `?version=${enc(version)}` : "");

export const frameworks = {
  list: (signal?: AbortSignal) => request<Record<FrameworkName, FrameworkVersions>>("GET", "/frameworks", { signal }),
  matrix: (fw: FrameworkName, version: string | null, signal?: AbortSignal) =>
    request<Matrix>("GET", `/frameworks/${fw}/matrix${q(version)}`, { signal }),
  cell: (fw: FrameworkName, id: string, version: string | null, signal?: AbortSignal) =>
    request<CellDetail>("GET", `/frameworks/${fw}/matrix/${enc(id)}${q(version)}`, { signal }),
};

// Finding mappings (13B): backend/src/argus/frameworks/mapping.py and api/frameworks_routes.py. Suggestions and
// facts are recomputed per request and never stored; only decisions are, on a new finding version.

export interface MappingFact {
  fact_id: string;
  kind: string;
  value: string;
  category: string;
  origin: string;
}

export type MappingSource = "rule" | "model" | "analyst";

export interface MappingSuggestion {
  framework: FrameworkName;
  external_id: string;
  name: string;
  kind: string;
  source: MappingSource;
  rule_id: string | null;
  matched_facts: string[];
  contrary_facts: string[];
  rationale: string | null;
  snapshot: SnapshotRef;
}

export interface MappingRejected {
  framework: string;
  external_id: string;
  source: MappingSource;
  rule_id: string | null;
  reason: string;
  detail: string[];
}

export interface MappingModelState {
  state: "not_requested" | "unavailable" | "failed" | "complete" | "abstained" | "skipped";
  reason: string | null;
  provenance: { provider: string; model: string } | null;
}

export interface MappingResult {
  state: "suggested" | "abstained" | "unavailable";
  reasons: string[];
  catalogs: Partial<Record<FrameworkName, SnapshotRef | null>>;
  local_mappings_version: number;
  facts: MappingFact[];
  missing: string[];
  suggestions: MappingSuggestion[];
  rejected: MappingRejected[];
  model: MappingModelState;
}

export interface FindingMapping {
  framework: FrameworkName;
  technique_id: string;
  catalog_version: string;
  catalog_sha256: string | null;
  analyst_decision: "pending" | "accepted" | "rejected";
  matched_facts: string[];
  contrary_facts: string[];
  source: MappingSource | null;
  rule_id: string | null;
  edited_from: string | null;
  decided_by: string | null;
  decided_at: string | null;
  note: string | null;
}

export interface MappingsView {
  finding_id: string;
  version: number;
  latest_version: number;
  catalogs: Partial<Record<FrameworkName, SnapshotRef | null>>;
  mappings: { mapping: FindingMapping; snapshot_active: boolean }[];
}

export interface MappingDecision {
  framework: FrameworkName;
  external_id: string;
  decision: "accepted" | "rejected";
  source: MappingSource;
  rule_id?: string | null;
  edited_from?: string | null;
  matched_facts?: string[];
  contrary_facts?: string[];
  note?: string | null;
}

export const mappingsApi = {
  list: (fid: string, signal?: AbortSignal) => request<MappingsView>("GET", `/findings/${enc(fid)}/mappings`, { signal }),
  suggest: (fid: string, model: boolean) =>
    request<MappingResult>("POST", `/findings/${enc(fid)}/mappings/suggest${model ? "?model=true" : ""}`),
  /** A new finding version; 409 version_conflict when `baseVersion` is not the latest, 422 mapping_rejected for an
   *  unknown, retired or unsupported ID. */
  decide: (fid: string, baseVersion: number, decisions: MappingDecision[]) =>
    request<unknown>("POST", `/findings/${enc(fid)}/mappings/decide`, { body: { base_version: baseVersion, decisions } }),
};
