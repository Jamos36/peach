// Relationships tab panels (14B): truncation per answer, node and edge detail, tables equivalent to the drawing,
// common resources of two accounts and the path view over the loaded graph.

import { useMemo, useState } from "react";
import { SHARED_LABEL, type EdgeRow, type GraphEdge, type GraphNode, type NodeRow } from "../../api/graph";
import { DataTable, type Column } from "../../components/DataTable";
import { Chip } from "../../components/ui";
import { refText } from "../timeline/RankedPeriods";
import {
  BASIS_TEXT, commonResources, EDGE_TEXT, interactions, KIND_TEXT, nodeName, OWNERSHIP_TEXT, periodText, shortestPath, type Loaded,
} from "./model";

type Nodes = Map<string, GraphNode>;

// ---- truncation ---------------------------------------------------------------------------------------------

/** Each server answer's truncation on its own line: neighbors not followed and nodes not added are separate counts. */
export function TruncationNotes({ g, nodeById }: { g: Loaded; nodeById: Nodes }) {
  return (
    <ul className="plain-list graph-truncation" aria-label="Truncation">
      {g.expansions.map((x, i) => {
        const t = x.truncation;
        const what = x.anchor ? `Neighborhood of ${nodeName(nodeById.get(x.anchor), x.anchor)} (depth ${x.depth})` : `Run accounts (depth ${x.depth})`;
        const cut = t.neighbors_omitted > 0 || t.nodes_omitted > 0 || t.depth_limited > 0 || t.retrieval;
        return (
          <li key={i} className={`notice ${cut ? "notice-warn" : "notice-muted"}`} data-truncation={i}>
            <strong>{what}:</strong>{" "}
            {cut ? (
              <>
                <span data-testid="neighbors-omitted">{t.neighbors_omitted} neighbor edges not followed (per-node cap)</span>
                {" · "}<span data-testid="nodes-omitted">{t.nodes_omitted} nodes not added (node cap)</span>
                {" · "}<span>{t.depth_limited} nodes at the depth limit have further neighbors</span>
                {t.retrieval && <>{" · "}<span>a source read stopped at the event cap or failed: records may be missing</span></>}
              </>
            ) : "complete within the requested depth"}
          </li>
        );
      })}
    </ul>
  );
}

// ---- detail -------------------------------------------------------------------------------------------------

export function NodeDetail({ node: n, busy, onExpand, nodeById }: { node: GraphNode; busy: boolean; onExpand: () => void; nodeById: Nodes }) {
  return (
    <section className="drawer graph-detail" aria-labelledby="gr-node-head">
      <h2 id="gr-node-head" className="section-title">{nodeName(n, n.node_id)}</h2>
      <dl className="facts">
        <dt>Node</dt><dd><code>{n.node_id}</code></dd>
        <dt>Seen</dt><dd>{n.first_seen && n.last_seen ? periodText({ start: n.first_seen, end: n.last_seen }) : <span className="unknown">not stated</span>}</dd>
        <dt>Records</dt><dd className="tabular">{n.records}</dd>
        {n.account_types.length > 0 && <><dt>Account types</dt><dd>{n.account_types.join(", ")}</dd></>}
        {n.ownership && <><dt>Used by</dt><dd>{OWNERSHIP_TEXT[n.ownership]}{n.ownership !== "single" && <Chip tone="warn">{SHARED_LABEL}</Chip>}</dd></>}
        {n.accounts.length > 0 && <><dt>Run accounts</dt><dd>{n.accounts.map((a) => <code key={a}>{nodeById.get(a)?.label ?? a}</code>)}</dd></>}
        <dt>Identities outside the run</dt><dd className="tabular">{n.other_identities} <span className="chip-note">(count only; never shown)</span></dd>
        {n.unattributed_records > 0 && <><dt>Unattributed records</dt><dd className="tabular">{n.unattributed_records}</dd></>}
      </dl>
      <button type="button" className="button" disabled={busy} onClick={onExpand}>{busy ? "Expanding…" : "Expand neighborhood"}</button>
    </section>
  );
}

export function EdgeDetail({ edge: e, nodeById, onEvidence }: { edge: GraphEdge; nodeById: Nodes; onEvidence: () => void }) {
  return (
    <section className="drawer graph-detail" aria-labelledby="gr-edge-head">
      <h2 id="gr-edge-head" className="section-title">
        {nodeName(nodeById.get(e.source), e.source)} {EDGE_TEXT[e.kind]} {nodeName(nodeById.get(e.target), e.target)}
      </h2>
      <dl className="facts">
        <dt>Period</dt><dd data-testid="edge-period">{periodText(e.period)} <span className="chip-note">(end exclusive)</span></dd>
        <dt>Records</dt><dd className="tabular">{e.records ?? <span className="unknown">not a record count</span>}</dd>
        <dt>Sources</dt><dd>{e.source_ids.map((s) => <code key={s}>{s}</code>)}</dd>
        <dt>Lineages</dt><dd>{e.lineages.length} independent: {e.lineages.map((s) => <code key={s}>{s}</code>)}</dd>
        <dt>Confidence basis</dt><dd>{BASIS_TEXT[e.basis]} <code>{e.basis}</code>{e.authorities.length > 0 && <span className="chip-note">asserted by {e.authorities.join(", ")}</span>}</dd>
        {e.ambiguous && <><dt>Ownership</dt><dd><Chip tone="warn">{SHARED_LABEL}</Chip></dd></>}
        {e.note && <><dt>Note</dt><dd>{e.note}</dd></>}
        <dt>Evidence</dt>
        <dd>
          {e.refs.length === 0 ? <span className="muted">no event references</span> : (
            <>
              <ul className="plain-list">{e.refs.map((r) => <li key={`${r.source_id}|${refText(r)}`}><code>{r.source_id}</code> <code>{refText(r)}</code></li>)}</ul>
              <button type="button" className="button" onClick={onEvidence}>Open evidence ({e.refs.length})</button>
            </>
          )}
          {e.refs_truncated && <span className="chip-note">More records exist; references are a bounded sample.</span>}
        </dd>
      </dl>
    </section>
  );
}

// ---- tables -------------------------------------------------------------------------------------------------

/** One row per drawn node and per drawn edge: the same counts as the drawing. */
export function GraphTables({ g, nodes, edges, busy, onNode, onEdge, onExpand }: {
  g: Loaded; nodes: GraphNode[]; edges: GraphEdge[]; busy: string | null; onNode: (id: string) => void; onEdge: (e: GraphEdge) => void;
  onExpand: (id: string) => void;
}) {
  const nodeIds = new Set(nodes.map((n) => n.node_id));
  const edgeIds = new Map(edges.map((e) => [e.edge_id, e]));
  const nodeRows = g.nodeRows.filter((r) => nodeIds.has(r.node_id));
  const edgeRows = g.edgeRows.filter((r) => edgeIds.has(r.edge_id));
  const nodeCols: Column<NodeRow>[] = [
    { key: "kind", header: "Kind", value: (r) => KIND_TEXT[r.kind] },
    { key: "label", header: "Label", value: (r) => r.label ?? r.node_id },
    { key: "first", header: "First seen (UTC)", value: (r) => r.first_seen, render: (r) => <span className="nowrap tabular">{r.first_seen?.replace("T", " ").replace(/(\.\d+)?(\+00:00|Z)$/, "") ?? <span className="unknown">not stated</span>}</span> },
    { key: "last", header: "Last seen (UTC)", value: (r) => r.last_seen, render: (r) => <span className="nowrap tabular">{r.last_seen?.replace("T", " ").replace(/(\.\d+)?(\+00:00|Z)$/, "") ?? <span className="unknown">not stated</span>}</span> },
    { key: "records", header: "Records", value: (r) => r.records, numeric: true },
    { key: "own", header: "Used by", value: (r) => (r.ownership ? OWNERSHIP_TEXT[r.ownership] : null), render: (r) => r.ownership ? OWNERSHIP_TEXT[r.ownership] : <span className="muted">n/a</span> },
    { key: "others", header: "Outside identities (count)", value: (r) => r.other_identities, numeric: true },
    { key: "act", header: "Actions", value: () => null, render: (r) => (
      <span className="chip-row">
        <button type="button" className="link-button" onClick={() => onNode(r.node_id)}>Details</button>
        <button type="button" className="link-button" disabled={busy === r.node_id} onClick={() => onExpand(r.node_id)}>Expand</button>
      </span>
    ) },
  ];
  const edgeCols: Column<EdgeRow>[] = [
    { key: "from", header: "From", value: (r) => r.source_label ?? r.source },
    { key: "kind", header: "Relation", value: (r) => EDGE_TEXT[r.kind] },
    { key: "to", header: "To", value: (r) => r.target_label ?? r.target },
    { key: "period", header: "Period (UTC, end exclusive)", value: (r) => r.start, render: (r) => <span className="tabular">{periodText({ start: r.start, end: r.end })}</span> },
    { key: "records", header: "Records", value: (r) => r.records, numeric: true, render: (r) => r.records ?? <span className="unknown">not a count</span> },
    { key: "sources", header: "Sources", value: (r) => r.sources },
    { key: "lineages", header: "Lineages", value: (r) => r.lineages, numeric: true },
    { key: "basis", header: "Basis", value: (r) => BASIS_TEXT[r.basis] },
    { key: "amb", header: "Shared end", value: (r) => (r.ambiguous ? "yes" : "no") },
    { key: "act", header: "Actions", value: () => null, render: (r) => <button type="button" className="link-button" onClick={() => onEdge(edgeIds.get(r.edge_id)!)}>Details</button> },
  ];
  return (
    <div className="graph-tables">
      <h3 className="section-title" id="gr-nodes-title">Nodes ({nodeRows.length})</h3>
      <DataTable caption={`Graph nodes (${nodeRows.length})`} columns={nodeCols} rows={nodeRows} rowKey={(r) => r.node_id}
                 empty={<p>No nodes for this query and window. Widen the window or load a greater depth.</p>} />
      <h3 className="section-title" id="gr-edges-title">Edges ({edgeRows.length})</h3>
      <DataTable caption={`Graph edges (${edgeRows.length})`} columns={edgeCols} rows={edgeRows} rowKey={(r) => r.edge_id}
                 empty={<p>No edges for this query and window.</p>} />
    </div>
  );
}

// ---- common resources ---------------------------------------------------------------------------------------

export function CommonResources({ g, nodeById }: { g: Loaded; nodeById: Nodes }) {
  const accounts = g.nodes.filter((n) => n.kind === "account" || n.kind === "agent").sort((a, b) => a.node_id.localeCompare(b.node_id));
  const [a, setA] = useState(accounts[0]?.node_id ?? "");
  const [b, setB] = useState(accounts[1]?.node_id ?? "");
  const common = useMemo(() => commonResources(g, a, b), [g, a, b]);
  const direct = useMemo(() => interactions(g.edges, a, b), [g.edges, a, b]);
  const label = (id: string) => nodeById.get(id)?.label ?? id;
  return (
    <section className="panel" aria-labelledby="gr-common">
      <h2 id="gr-common" className="section-title">Common resources of two accounts</h2>
      <p className="notice notice-warn graph-shared-label" role="note"><strong>{SHARED_LABEL}</strong>. Devices and resources used by both accounts are listed for context; no owner is chosen and no link between the accounts is drawn from them.</p>
      {accounts.length < 2 ? <p className="muted">Fewer than two accounts are loaded. Expand the graph to compare accounts.</p> : (
        <>
          <div className="inline-form">
            <label>First account{" "}
              <select value={a} onChange={(e) => setA(e.target.value)}>{accounts.map((n) => <option key={n.node_id} value={n.node_id}>{n.label ?? n.node_id}</option>)}</select>
            </label>
            <label>Second account{" "}
              <select value={b} onChange={(e) => setB(e.target.value)}>{accounts.map((n) => <option key={n.node_id} value={n.node_id}>{n.label ?? n.node_id}</option>)}</select>
            </label>
          </div>
          {a === b ? <p className="muted">Choose two different accounts.</p> : common.length === 0
            ? <p className="muted" role="status">No device or resource in the loaded graph lists both {label(a)} and {label(b)} as users.</p>
            : (
              <ul className="plain-list graph-common" aria-label="Common devices and resources">
                {common.map(({ node, shared }) => (
                  <li key={node.node_id}>
                    <strong>{nodeName(node, node.node_id)}</strong>{" "}
                    <Chip tone="warn">{shared?.label ?? SHARED_LABEL}</Chip>{" "}
                    <span className="chip-note">
                      {node.ownership ? OWNERSHIP_TEXT[node.ownership] : "use not stated"}
                      {shared?.overlap ? `; same-time use ${periodText(shared.overlap)}` : "; no same-time use"}
                      {`; ${node.other_identities} identities outside the run (count only)`}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          {a !== b && direct.length > 0 && (
            <p className="hint">Configured direct-interaction records join these accounts: {direct.map((e) => `${periodText(e.period)} (${e.records ?? "?"} records, ${e.source_ids.join(", ")})`).join("; ")}.</p>
          )}
        </>
      )}
    </section>
  );
}

// ---- paths --------------------------------------------------------------------------------------------------

export function PathView({ nodes, edges, nodeById, ends, onEnds, onEdge }: {
  nodes: GraphNode[]; edges: GraphEdge[]; nodeById: Nodes; ends: { from: string; to: string };
  onEnds: (e: { from: string; to: string }) => void; onEdge: (e: GraphEdge) => void;
}) {
  const sorted = [...nodes].sort((x, y) => x.node_id.localeCompare(y.node_id));
  const path = ends.from && ends.to && ends.from !== ends.to ? shortestPath(edges, ends.from, ends.to) : undefined;
  const opt = (n: GraphNode) => <option key={n.node_id} value={n.node_id}>{nodeName(n, n.node_id)}</option>;
  return (
    <section className="panel" aria-labelledby="gr-path">
      <h2 id="gr-path" className="section-title">Path within loaded graph</h2>
      <p className="hint">Fewest edges between two nodes over what is loaded and shown. It is not a search of the whole run: expand nodes to load more. A path states records per edge, not a relationship between its ends.</p>
      <div className="inline-form">
        <label>From{" "}<select value={ends.from} onChange={(e) => onEnds({ ...ends, from: e.target.value })}><option value="">Choose…</option>{sorted.map(opt)}</select></label>
        <label>To{" "}<select value={ends.to} onChange={(e) => onEnds({ ...ends, to: e.target.value })}><option value="">Choose…</option>{sorted.map(opt)}</select></label>
      </div>
      {path === null && <p className="muted" role="status">No path within the loaded graph.</p>}
      {path && path.length > 0 && (
        <ol className="graph-path" aria-label="Path edges">
          {path.map((e) => {
            return (
              <li key={e.edge_id}>
                <button type="button" className="link-button" onClick={() => onEdge(e)}>
                  {nodeName(nodeById.get(e.source), e.source)} {EDGE_TEXT[e.kind]} {nodeName(nodeById.get(e.target), e.target)}
                </button>
                <span className="chip-note"> {periodText(e.period)} · {e.records ?? "not a count"} records · sources {e.source_ids.join(", ")} · basis: {BASIS_TEXT[e.basis]}{e.ambiguous ? ` · ${SHARED_LABEL}` : ""}</span>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
