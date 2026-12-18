// Relationship graph (14A): a case-scoped graph of one run, rebuilt per request and never stored.
// Types mirror backend/src/argus/graph/model.py and backend/src/argus/api/graph_routes.py.

import { request, type Interval } from "./client";
import type { EventRef } from "./analysis";

export type NodeKind = "account" | "agent" | "device" | "resource" | "model" | "observation";
export const NODE_KINDS: NodeKind[] = ["account", "agent", "device", "resource", "model", "observation"];

export type EdgeKind =
  | "used_on" | "accessed" | "resource_on_device" | "authorized" | "transferred" | "present" | "executed"
  | "remotely_invoked" | "acted_for" | "recorded_for" | "names_device" | "names_resource" | "linked" | "interacted";

export type Basis =
  | "direct_subject_reference" | "directory_authority" | "strong_key" | "weak_name_match" | "ambiguous_match"
  | "unmatched_artifact" | "grant_authority" | "delegation_authority" | "same_record" | "shared_resource_key"
  | "same_subject_sequence" | "configured_direct_interaction";

export type Ownership = "single" | "sequential" | "shared";

/** The server's fixed label for devices and resources used by several identities. */
export const SHARED_LABEL = "shared infrastructure — not evidence of collaboration";

export interface GraphNode {
  node_id: string;
  kind: NodeKind;
  label: string | null; // inert text from records or the catalog
  first_seen: string | null;
  last_seen: string | null;
  records: number;
  account_types: string[];
  ownership: Ownership | null;
  accounts: string[]; // run account node ids that used a device or resource
  other_identities: number; // outside the run or unresolved: count only
  unattributed_records: number;
}

export interface GraphEdge {
  edge_id: string;
  kind: EdgeKind;
  source: string;
  target: string;
  period: Interval;
  source_ids: string[];
  lineages: string[];
  records: number | null; // null: not a record count (grants, links)
  refs: EventRef[];
  refs_truncated: boolean;
  basis: Basis;
  authorities: string[];
  ambiguous: boolean;
  note: string | null;
}

export interface SharedInfrastructure {
  node_id: string;
  kind: NodeKind;
  ownership: Ownership;
  accounts: string[];
  other_identities: number;
  overlap: Interval | null;
  label: string;
}

export interface Truncation {
  retrieval: boolean;
  neighbors_omitted: number;
  nodes_omitted: number;
  depth_limited: number;
}

export interface NodeRow {
  node_id: string;
  kind: NodeKind;
  label: string | null;
  first_seen: string | null;
  last_seen: string | null;
  records: number;
  ownership: Ownership | null;
  other_identities: number;
}

export interface EdgeRow {
  edge_id: string;
  kind: EdgeKind;
  source: string;
  source_label: string | null;
  target: string;
  target_label: string | null;
  start: string;
  end: string;
  records: number | null;
  sources: string;
  lineages: number;
  basis: Basis;
  ambiguous: boolean;
}

export interface SourceRead {
  source_id: string;
  state: string;
  reason: string | null;
  rows: number;
  withheld: number;
}

export interface Neighborhood {
  anchor: string | null;
  depth: number;
  kinds: NodeKind[] | null;
  nodes: GraphNode[];
  edges: GraphEdge[];
  shared_infrastructure: SharedInfrastructure[];
  truncation: Truncation;
  table: { nodes: NodeRow[]; edges: EdgeRow[] };
  inputs: { sources: SourceRead[]; rows: number; correlation_summaries: number; aigov_review: boolean };
  statement: string;
}

export interface GraphView {
  job_id: string;
  state: "available" | "expired" | "config_unset";
  reason: string | null;
  graph: Neighborhood | null;
}

export interface GraphQuery {
  depth?: number;
  kinds?: NodeKind[];
}

const enc = encodeURIComponent;

function qs(q: GraphQuery & { anchor?: string }): string {
  const p = new URLSearchParams();
  if (q.anchor) p.set("anchor", q.anchor);
  if (q.depth !== undefined) p.set("depth", String(q.depth));
  if (q.kinds && q.kinds.length > 0) p.set("kinds", q.kinds.join(","));
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const graph = {
  /** Every run account as a seed (no anchor), or the neighborhood of `anchor`. */
  view: (job: string, q: GraphQuery & { anchor?: string } = {}, signal?: AbortSignal) =>
    request<GraphView>("GET", `/investigations/${enc(job)}/graph${qs(q)}`, { signal }),
  node: (job: string, nodeId: string, q: GraphQuery = {}, signal?: AbortSignal) =>
    request<GraphView>("GET", `/investigations/${enc(job)}/graph/node/${enc(nodeId)}${qs(q)}`, { signal }),
};
