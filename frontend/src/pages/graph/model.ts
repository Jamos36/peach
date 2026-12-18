// Relationship graph (14B), pure helpers: merge expansions, deterministic layout, client-side paths over the loaded
// graph only, common resources of two accounts and a time-window filter over edge periods.

import type { EdgeRow, GraphEdge, GraphNode, Neighborhood, NodeKind, NodeRow, SharedInfrastructure, Truncation } from "../../api/graph";

/** One server answer kept with what was asked: its truncation is reported on its own, never summed. */
export interface Expansion {
  anchor: string | null;
  depth: number;
  truncation: Truncation;
}

export interface Loaded {
  nodes: GraphNode[];
  edges: GraphEdge[];
  shared: SharedInfrastructure[];
  nodeRows: NodeRow[];
  edgeRows: EdgeRow[];
  expansions: Expansion[];
  seeds: string[]; // the first answer's anchor, or its accounts and agents
  statement: string;
}

const byId = <T,>(items: T[], key: (t: T) => string): T[] => [...new Map(items.map((i) => [key(i), i])).values()];

export function initial(n: Neighborhood): Loaded {
  return {
    nodes: n.nodes, edges: n.edges, shared: n.shared_infrastructure, nodeRows: n.table.nodes, edgeRows: n.table.edges,
    expansions: [{ anchor: n.anchor, depth: n.depth, truncation: n.truncation }],
    seeds: n.anchor ? [n.anchor] : n.nodes.filter((x) => x.kind === "account" || x.kind === "agent").map((x) => x.node_id),
    statement: n.statement,
  };
}

/** Adds an expansion to what is loaded (nodes and edges by id; the latest server values win). */
export function merge(g: Loaded, n: Neighborhood): Loaded {
  return {
    ...g,
    nodes: byId([...g.nodes, ...n.nodes], (x) => x.node_id),
    edges: byId([...g.edges, ...n.edges], (x) => x.edge_id),
    shared: byId([...g.shared, ...n.shared_infrastructure], (x) => x.node_id),
    nodeRows: byId([...g.nodeRows, ...n.table.nodes], (x) => x.node_id),
    edgeRows: byId([...g.edgeRows, ...n.table.edges], (x) => x.edge_id),
    expansions: [...g.expansions, { anchor: n.anchor, depth: n.depth, truncation: n.truncation }],
  };
}

export interface TimeWindow {
  start: number; // ms, UTC
  end: number;
}

export function overlaps(e: { period: { start: string; end: string } }, w: TimeWindow): boolean {
  return Date.parse(e.period.end) > w.start && Date.parse(e.period.start) < w.end;
}

/** Edges active in the window, and the nodes they touch plus the seeds. Without a window: everything loaded. */
export function visible(g: Loaded, w: TimeWindow | null): { nodes: GraphNode[]; edges: GraphEdge[] } {
  if (!w) return { nodes: g.nodes, edges: g.edges };
  const edges = g.edges.filter((e) => overlaps(e, w));
  const keep = new Set([...g.seeds, ...edges.flatMap((e) => [e.source, e.target])]);
  return { nodes: g.nodes.filter((n) => keep.has(n.node_id)), edges };
}

/** Shortest path (fewest edges) over the given edges, both directions. null: no path within what is loaded. */
export function shortestPath(edges: GraphEdge[], from: string, to: string): GraphEdge[] | null {
  if (from === to) return [];
  const adj = new Map<string, { e: GraphEdge; o: string }[]>();
  const add = (a: string, e: GraphEdge, o: string) => adj.set(a, [...(adj.get(a) ?? []), { e, o }]);
  for (const e of [...edges].sort((a, b) => a.edge_id.localeCompare(b.edge_id))) {
    add(e.source, e, e.target);
    add(e.target, e, e.source);
  }
  const prev = new Map<string, { e: GraphEdge; from: string }>();
  const seen = new Set([from]);
  let frontier = [from];
  while (frontier.length > 0 && !seen.has(to)) {
    const next: string[] = [];
    for (const n of frontier)
      for (const { e, o } of adj.get(n) ?? []) {
        if (seen.has(o)) continue;
        seen.add(o);
        prev.set(o, { e, from: n });
        next.push(o);
      }
    frontier = next;
  }
  if (!seen.has(to)) return null;
  const path: GraphEdge[] = [];
  for (let at = to; at !== from; ) {
    const p = prev.get(at)!;
    path.unshift(p.e);
    at = p.from;
  }
  return path;
}

/** Devices and resources whose recorded users include both accounts, with the shared-infrastructure context. */
export function commonResources(g: Loaded, a: string, b: string): { node: GraphNode; shared: SharedInfrastructure | undefined }[] {
  if (!a || !b || a === b) return [];
  return g.nodes
    .filter((n) => (n.kind === "device" || n.kind === "resource") && n.accounts.includes(a) && n.accounts.includes(b))
    .map((node) => ({ node, shared: g.shared.find((s) => s.node_id === node.node_id) }));
}

/** Direct-interaction edges between two accounts as returned by the server (configured interaction records only). */
export function interactions(edges: GraphEdge[], a: string, b: string): GraphEdge[] {
  return edges.filter((e) => e.kind === "interacted" && ((e.source === a && e.target === b) || (e.source === b && e.target === a)));
}

// ---- layout -------------------------------------------------------------------------------------------------

export const LAYOUT = { width: 720, height: 480, ring: 110 };
const KIND_ORDER: NodeKind[] = ["account", "agent", "device", "resource", "model", "observation"];

/** Deterministic radial layout: seeds in the middle, each further hop on the next ring, sorted by kind then id. */
export function layout(nodes: GraphNode[], edges: GraphEdge[], seeds: string[]): Map<string, { x: number; y: number; ring: number }> {
  if (nodes.length === 0) return new Map();
  const ids = new Set(nodes.map((n) => n.node_id));
  const ring = new Map<string, number>();
  let frontier = seeds.filter((s) => ids.has(s));
  frontier.forEach((s) => ring.set(s, 0));
  const adj = new Map<string, string[]>();
  for (const e of edges) {
    adj.set(e.source, [...(adj.get(e.source) ?? []), e.target]);
    adj.set(e.target, [...(adj.get(e.target) ?? []), e.source]);
  }
  for (let d = 1; frontier.length > 0; d++) {
    const next: string[] = [];
    for (const n of frontier)
      for (const o of adj.get(n) ?? [])
        if (ids.has(o) && !ring.has(o)) { ring.set(o, d); next.push(o); }
    frontier = next;
  }
  const maxRing = Math.max(0, ...ring.values());
  for (const n of nodes) if (!ring.has(n.node_id)) ring.set(n.node_id, maxRing + 1); // not connected to a seed here
  const groups = new Map<number, GraphNode[]>();
  for (const n of nodes) groups.set(ring.get(n.node_id)!, [...(groups.get(ring.get(n.node_id)!) ?? []), n]);
  const rings = [...groups.keys()].sort((a, b) => a - b);
  const offset = groups.get(rings[0]!)!.length === 1 ? 0 : 1; // one seed sits in the centre; several form a ring
  const step = Math.min(LAYOUT.ring, (Math.min(LAYOUT.width, LAYOUT.height) / 2 - 30) / Math.max(1, rings.length - 1 + offset));
  const cx = LAYOUT.width / 2, cy = LAYOUT.height / 2;
  const out = new Map<string, { x: number; y: number; ring: number }>();
  rings.forEach((r, i) => {
    const members = groups.get(r)!.sort((a, b) => KIND_ORDER.indexOf(a.kind) - KIND_ORDER.indexOf(b.kind) || a.node_id.localeCompare(b.node_id));
    const radius = (i + offset) * step;
    members.forEach((n, j) => {
      const angle = (2 * Math.PI * j) / members.length - Math.PI / 2 + (i % 2 ? Math.PI / members.length : 0);
      out.set(n.node_id, { x: cx + radius * Math.cos(angle), y: cy + radius * Math.sin(angle), ring: r });
    });
  });
  return out;
}

// ---- text ---------------------------------------------------------------------------------------------------

export const KIND_TEXT: Record<NodeKind, string> = {
  account: "Account", agent: "Delegated agent", device: "Device", resource: "Resource", model: "Model", observation: "Observation",
};

export const EDGE_TEXT: Record<GraphEdge["kind"], string> = {
  used_on: "used on", accessed: "accessed", resource_on_device: "resource on device", authorized: "authorized for",
  transferred: "transferred", present: "present", executed: "executed", remotely_invoked: "remotely invoked",
  acted_for: "acted for", recorded_for: "recorded for", names_device: "names device", names_resource: "names resource",
  linked: "linked (09A)", interacted: "configured direct interaction",
};

export const BASIS_TEXT: Record<GraphEdge["basis"], string> = {
  direct_subject_reference: "source names the approved subject",
  directory_authority: "identity directory at the record's time",
  strong_key: "strong key (hash or route)",
  weak_name_match: "name match only (weak)",
  ambiguous_match: "several catalog entries fit (ambiguous)",
  unmatched_artifact: "artifact without a catalog entry",
  grant_authority: "access grant export",
  delegation_authority: "delegation export",
  same_record: "named by the same records",
  shared_resource_key: "shared resource key (09A)",
  same_subject_sequence: "same subject sequence (09A)",
  configured_direct_interaction: "configured direct-interaction records",
};

export const OWNERSHIP_TEXT: Record<NonNullable<GraphNode["ownership"]>, string> = {
  single: "one identity", sequential: "several identities, one after another", shared: "several identities at the same time",
};

export function nodeName(n: GraphNode | undefined, id: string): string {
  if (!n) return id;
  return `${KIND_TEXT[n.kind]} ${n.label ?? n.node_id}`;
}

/** "2026-01-04 10:00:00 to 2026-01-04 11:00:00 UTC" (end exclusive, as the server states it). */
export function periodText(p: { start: string; end: string }): string {
  const f = (s: string) => s.replace("T", " ").replace(/(\.\d+)?(\+00:00|Z)$/, "");
  return `${f(p.start)} to ${f(p.end)} UTC`;
}
