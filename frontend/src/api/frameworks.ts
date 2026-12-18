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
