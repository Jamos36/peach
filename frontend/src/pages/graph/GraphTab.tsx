// Relationships tab (14B) over the case-scoped run graph (14A): expandable neighborhoods with truncation reported
// per answer, common resources of two accounts (shared infrastructure is never evidence of collaboration), paths
// within the loaded graph, a timeline window synchronized with the explorer (10B) and tables equivalent to the
// drawing. The drawing is hand-rolled SVG with a deterministic radial layout; the server caps node counts, so no
// GPU or canvas renderer is used (see frontend/README.md: evaluate only after profiling shows a need).
// Only this tab depends on the graph module: without it the tab is absent and the timeline is unchanged.

import { useCallback, useMemo, useState, type FormEvent, type KeyboardEvent } from "react";
import { analysis } from "../../api/analysis";
import { ApiError, describeError, type Investigation } from "../../api/client";
import { graph, NODE_KINDS, type GraphEdge, type GraphNode, type NodeKind } from "../../api/graph";
import { Result, useLoad } from "../../components/Load";
import { Chip } from "../../components/ui";
import type { WindowTarget } from "../../workspace/Bookmarks";
import { EvidenceDrawer, type DrawerTarget } from "../timeline/EvidenceDrawer";
import { Explorer } from "../timeline/Explorer";
import { clampView, intervalView, type View } from "../timeline/lod";
import { CommonResources, EdgeDetail, GraphTables, NodeDetail, PathView, TruncationNotes } from "./GraphPanels";
import { EDGE_TEXT, initial, KIND_TEXT, layout, LAYOUT, merge, nodeName, shortestPath, visible, type Loaded } from "./model";

export type Selection = { kind: "node"; id: string } | { kind: "edge"; id: string } | null;

interface Query {
  depth: number;
  kinds: NodeKind[];
}

function deniedText(err: unknown): string | null {
  if (!(err instanceof ApiError)) return null;
  if (err.status === 404) return "Not found in this run's graph, or the run is not in your cases. Nothing is shown.";
  if (err.status === 403) return "The approved scope does not allow reading this run's records now. Nothing is shown.";
  if (err.status === 424) return "The relationship graph is not available for this run (module or source unavailable).";
  return null;
}

export function GraphTab({ run, onOpenTimeline }: { run: Investigation; onOpenTimeline: (w: WindowTarget) => void }) {
  const job = run.job_id;
  const [form, setForm] = useState<Query>({ depth: 1, kinds: [] });
  const [query, setQuery] = useState<Query>(form);
  const fetchGraph = useCallback((s: AbortSignal) => graph.view(job, { depth: query.depth, kinds: query.kinds }, s), [job, query]);
  const [load, retry] = useLoad(fetchGraph);

  function submit(e: FormEvent) {
    e.preventDefault();
    setQuery({ ...form });
  }

  return (
    <div className="graph-tab">
      <form className="inline-form graph-controls" onSubmit={submit} aria-label="Graph query">
        <label htmlFor="gr-depth">Depth (hops)</label>
        <input id="gr-depth" type="number" min={0} step={1} value={form.depth} className="num-input"
               onChange={(e) => setForm((f) => ({ ...f, depth: Math.max(0, Math.floor(Number(e.target.value) || 0)) }))} />
        <fieldset className="gr-kinds">
          <legend>Expand into (none ticked: every kind)</legend>
          {NODE_KINDS.map((k) => (
            <label key={k}>
              <input type="checkbox" checked={form.kinds.includes(k)}
                     onChange={(e) => setForm((f) => ({ ...f, kinds: e.target.checked ? [...f.kinds, k] : f.kinds.filter((x) => x !== k) }))} />{" "}
              {KIND_TEXT[k]}
            </label>
          ))}
        </fieldset>
        <button type="submit" className="button">Load graph</button>
      </form>
      <p className="hint">Built live from the run's records inside its approved scope and discarded after each answer; the server caps depth, neighbors per node and nodes.</p>
      {load.state === "error" && deniedText(load.error) ? (
        <p className="notice notice-muted" role="status">{deniedText(load.error)} <code>{describeError(load.error).code}</code></p>
      ) : (
        <Result load={load} retry={retry}>
          {(v) => v.state === "config_unset" ? <p className="notice notice-muted" role="status">The relationship graph is not configured on this server: an approved site graph configuration is needed.</p>
            : v.state === "expired" ? <p className="notice notice-muted" role="status">This run's data or approved scope has expired; the graph can no longer be built. <code>{v.reason}</code></p>
            : v.graph && <GraphWorkspace key={JSON.stringify(query)} run={run} first={initial(v.graph)} query={query} onOpenTimeline={onOpenTimeline} />}
        </Result>
      )}
    </div>
  );
}

function GraphWorkspace({ run, first, query, onOpenTimeline }: {
  run: Investigation; first: Loaded; query: Query; onOpenTimeline: (w: WindowTarget) => void;
}) {
  const job = run.job_id;
  const [g, setG] = useState<Loaded>(first);
  const [sel, setSel] = useState<Selection>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [expandError, setExpandError] = useState<{ node: string; text: string } | null>(null);
  const [mode, setMode] = useState<"graph" | "tables">("graph");
  const [drawer, setDrawer] = useState<DrawerTarget | null>(null);
  const [pathEnds, setPathEnds] = useState<{ from: string; to: string }>({ from: "", to: "" });

  // Synchronized timeline window (shared with the explorer below; optional filter over edge periods).
  const runView = useMemo(() => intervalView(run.plan.interval), [run.plan.interval]);
  const [view, setView] = useState<View>(runView);
  const [filterOn, setFilterOn] = useState(false);
  const [subject, setSubject] = useState(run.plan.subject_ids[0] ?? "");
  const shown = useMemo(() => visible(g, filterOn ? view : null), [g, filterOn, view]);
  const nodeById = useMemo(() => new Map(g.nodes.map((n) => [n.node_id, n])), [g.nodes]);

  async function expand(nodeId: string) {
    setBusy(nodeId);
    setExpandError(null);
    try {
      const v = await graph.node(job, nodeId, { depth: Math.max(1, query.depth), kinds: query.kinds });
      if (v.state === "available" && v.graph) setG((cur) => merge(cur, v.graph!));
      else setExpandError({ node: nodeId, text: v.state === "expired" ? "The run's data or scope has expired. Nothing was added." : "The graph is not configured. Nothing was added." });
    } catch (err) {
      setExpandError({ node: nodeId, text: deniedText(err) ?? `${describeError(err).code}: ${describeError(err).message}` });
    } finally {
      setBusy(null);
    }
  }

  function selectEdge(e: GraphEdge) {
    setSel({ kind: "edge", id: e.edge_id });
    setView(clampView(intervalView(e.period), runView));
    const acct = [e.source, e.target].map((id) => nodeById.get(id)).find((n) => n && (n.kind === "account" || n.kind === "agent") && n.label && run.plan.subject_ids.includes(n.label));
    if (acct?.label) setSubject(acct.label);
  }

  const selectedEdge = sel?.kind === "edge" ? g.edges.find((e) => e.edge_id === sel.id) : undefined;
  const selectedNode = sel?.kind === "node" ? nodeById.get(sel.id) : undefined;
  const iso = (t: number) => new Date(t).toISOString();

  return (
    <>
      <p className="hint graph-statement">{g.statement}</p>
      <TruncationNotes g={g} nodeById={nodeById} />
      {expandError && (
        <p className="notice notice-warn" role="alert">Expanding {nodeName(nodeById.get(expandError.node), expandError.node)}: {expandError.text}</p>
      )}

      <section className="panel graph-sync" aria-labelledby="gr-sync">
        <h2 id="gr-sync" className="section-title">Timeline window</h2>
        <div className="inline-form">
          <label><input type="checkbox" checked={filterOn} onChange={(e) => setFilterOn(e.target.checked)} /> Show only edges active in this window</label>
          <span className="chip-note" data-testid="gr-window">{iso(view.start).slice(0, 19).replace("T", " ")} to {iso(view.end).slice(0, 19).replace("T", " ")} UTC</span>
          <button type="button" className="button" onClick={() => setView(runView)}>Whole run</button>
          <button type="button" className="button" onClick={() => onOpenTimeline({ start: iso(view.start), end: iso(view.end), subject: subject || null })}>Open this window in the Timeline tab</button>
          {filterOn && <span className="chip-note" role="status">{shown.edges.length} of {g.edges.length} loaded edges active in the window</span>}
        </div>
        <SyncedExplorer run={run} subject={subject} onSubject={setSubject} view={view} onView={setView} />
      </section>

      <span className="view-toggle" role="group" aria-label="Graph view">
        <button type="button" className="button" aria-pressed={mode === "graph"} onClick={() => setMode("graph")}>Graph and tables</button>
        <button type="button" className="button" aria-pressed={mode === "tables"} onClick={() => setMode("tables")}>Tables only</button>
      </span>

      <div className="graph-layout">
        <div className="graph-main">
          {mode === "graph" && (
            <GraphDrawing nodes={shown.nodes} edges={shown.edges} seeds={g.seeds} sel={sel} nodeById={nodeById}
                          path={pathEnds} onNode={(id) => setSel({ kind: "node", id })} onEdge={selectEdge} />
          )}
          {mode === "graph" && <GraphLegend />}
          <GraphTables g={g} nodes={shown.nodes} edges={shown.edges} busy={busy} onNode={(id) => setSel({ kind: "node", id })}
                       onEdge={selectEdge} onExpand={expand} />
        </div>
        <div className="graph-side">
          {selectedNode && <NodeDetail node={selectedNode} busy={busy === selectedNode.node_id} onExpand={() => expand(selectedNode.node_id)} nodeById={nodeById} />}
          {selectedEdge && (
            <EdgeDetail edge={selectedEdge} nodeById={nodeById}
                        onEvidence={() => setDrawer({ kind: "citation", refs: selectedEdge.refs, candidate: null,
                                                      label: `${nodeName(nodeById.get(selectedEdge.source), selectedEdge.source)} ${EDGE_TEXT[selectedEdge.kind]} ${nodeName(nodeById.get(selectedEdge.target), selectedEdge.target)}` })} />
          )}
          {!sel && <p className="muted">Select a node or an edge, in the drawing or the tables, to see its period, sources and basis.</p>}
          {drawer && <EvidenceDrawer key={drawer.label} jobId={job} sources={run.plan.source_ids} target={drawer} onClose={() => setDrawer(null)} />}
        </div>
      </div>

      <div className="graph-panels">
        <CommonResources g={g} nodeById={nodeById} />
        <PathView nodes={shown.nodes} edges={shown.edges} nodeById={nodeById} ends={pathEnds} onEnds={setPathEnds} onEdge={selectEdge} />
      </div>
    </>
  );
}

/** The explorer (10B) for one run subject, held on the graph's time window. */
function SyncedExplorer({ run, subject, onSubject, view, onView }: {
  run: Investigation; subject: string; onSubject: (s: string) => void; view: View; onView: (v: View) => void;
}) {
  const job = run.job_id;
  const [timeline, retry] = useLoad(useCallback((s: AbortSignal) => analysis.timeline(job, s), [job]));
  return (
    <>
      {run.plan.subject_ids.length > 1 && (
        <label>Subject{" "}
          <select value={subject} onChange={(e) => onSubject(e.target.value)}>
            {run.plan.subject_ids.map((s) => <option key={s}>{s}</option>)}
          </select>
        </label>
      )}
      <Result load={timeline} retry={retry}>
        {(t) => t.state !== "available"
          ? <p className="muted">The timeline is not available for this run ({t.state}); the window above can still filter the graph.</p>
          : <Explorer run={run} subject={subject} timeline={t} deviations={[]} changes={[]} candidates={[]} commandsOn={false}
                      view={view} onView={onView} compact />}
      </Result>
    </>
  );
}

const plural = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`;

const SHAPE: Record<NodeKind, string> = {
  account: "circle", agent: "circle", device: "square", resource: "diamond", model: "hexagon", observation: "dot",
};

function NodeMark({ kind, x, y }: { kind: NodeKind; x: number; y: number }) {
  const r = 9;
  switch (SHAPE[kind]) {
    case "square": return <rect x={x - r} y={y - r} width={2 * r} height={2 * r} />;
    case "diamond": return <path d={`M${x} ${y - r - 2} L${x + r + 2} ${y} L${x} ${y + r + 2} L${x - r - 2} ${y} Z`} />;
    case "hexagon": return <path d={Array.from({ length: 6 }, (_, i) => `${i ? "L" : "M"}${x + r * Math.cos((Math.PI / 3) * i)} ${y + r * Math.sin((Math.PI / 3) * i)}`).join(" ") + " Z"} />;
    case "dot": return <circle cx={x} cy={y} r={6} />;
    default: return <circle cx={x} cy={y} r={r} />;
  }
}

function GraphDrawing({ nodes, edges, seeds, sel, nodeById, path, onNode, onEdge }: {
  nodes: GraphNode[]; edges: GraphEdge[]; seeds: string[]; sel: Selection; nodeById: Map<string, GraphNode>;
  path: { from: string; to: string }; onNode: (id: string) => void; onEdge: (e: GraphEdge) => void;
}) {
  const pos = useMemo(() => layout(nodes, edges, seeds), [nodes, edges, seeds]);
  // The path chosen in the path view, over the same visible edges.
  const pathIds = useMemo(() => new Set((path.from && path.to ? shortestPath(edges, path.from, path.to) ?? [] : []).map((e) => e.edge_id)),
                          [path.from, path.to, edges]);
  const key = (fn: () => void) => (ev: KeyboardEvent) => {
    if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); fn(); }
  };
  if (nodes.length === 0) return <p className="muted">No nodes to draw for this query and window.</p>;
  return (
    <svg viewBox={`0 0 ${LAYOUT.width} ${LAYOUT.height}`} className="graph-svg" role="group"
         aria-label={`Relationship graph: ${plural(nodes.length, "node")}, ${plural(edges.length, "edge")}. The tables below list the same nodes and edges.`}
         data-nodes={nodes.length} data-edges={edges.length}>
      {edges.map((e) => {
        const a = pos.get(e.source), b = pos.get(e.target);
        if (!a || !b) return null;
        const on = sel?.kind === "edge" && sel.id === e.edge_id;
        const label = `${nodeName(nodeById.get(e.source), e.source)} ${EDGE_TEXT[e.kind]} ${nodeName(nodeById.get(e.target), e.target)}`;
        return (
          <g key={e.edge_id} role="button" tabIndex={0} aria-label={`Edge: ${label}`} aria-pressed={on} data-edge={e.edge_id}
             className={`gr-edge${on ? " is-selected" : ""}${e.ambiguous ? " is-ambiguous" : ""}${pathIds.has(e.edge_id) ? " is-path" : ""}${e.kind === "interacted" ? " is-interaction" : ""}`}
             onClick={() => onEdge(e)} onKeyDown={key(() => onEdge(e))}>
            <title>{label}</title>
            <line x1={a.x} y1={a.y} x2={b.x} y2={b.y} className="gr-edge-hit" />
            <line x1={a.x} y1={a.y} x2={b.x} y2={b.y} className="gr-edge-line" />
          </g>
        );
      })}
      {nodes.map((n) => {
        const p = pos.get(n.node_id);
        if (!p) return null;
        const on = sel?.kind === "node" && sel.id === n.node_id;
        const text = n.label ?? n.node_id;
        return (
          <g key={n.node_id} role="button" tabIndex={0} aria-label={`${nodeName(n, n.node_id)}${n.ownership && n.ownership !== "single" ? ", shared infrastructure" : ""}`}
             aria-pressed={on} data-node={n.node_id} data-kind={n.kind}
             className={`gr-node gr-kind-${n.kind}${on ? " is-selected" : ""}${seeds.includes(n.node_id) ? " is-seed" : ""}${n.ownership === "shared" || n.ownership === "sequential" ? " is-shared" : ""}`}
             onClick={() => onNode(n.node_id)} onKeyDown={key(() => onNode(n.node_id))}>
            <title>{nodeName(n, n.node_id)}</title>
            <NodeMark kind={n.kind} x={p.x} y={p.y} />
            <text x={p.x} y={p.y + 22} textAnchor="middle" className="gr-label">{text.length > 18 ? `${text.slice(0, 17)}…` : text}</text>
          </g>
        );
      })}
    </svg>
  );
}

function GraphLegend() {
  return (
    <ul className="tl-legend" aria-label="Graph legend">
      <li>circle: account or delegated agent · square: device · diamond: resource · hexagon: model · dot: observation</li>
      <li>dashed edge: the device or resource is used by several identities (no ownership implied)</li>
      <li>thick edge: the path chosen in the path view; outlined node: shared infrastructure</li>
      <li><Chip tone="off">Edges only state what records show</Chip></li>
    </ul>
  );
}
