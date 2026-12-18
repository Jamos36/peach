// 14B: relationships tab. Expansion through the API with truncation counts reported separately, permission 404
// shows no data, the fixed shared-infrastructure label, paths within the loaded graph, tables equivalent to the
// drawing, edge selection moving the synchronized timeline window, and the tab absent without the graph module
// while the timeline keeps working. Structural, API-shaped fixtures only (see AGENTS.md).
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { GraphEdge, GraphNode, GraphView, Neighborhood } from "../api/graph";
import { commonResources, initial, merge, shortestPath, visible } from "../pages/graph/model";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const J = "/investigations/job-1";
const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-05T00:00:00Z" };
const graphMod = mod("graph", { ui_routes: ["/graph"] });
const SHARED = "shared infrastructure — not evidence of collaboration";

function runBody() {
  return {
    job_id: "job-1", run_id: "run-1", plan_hash: "h", state: "complete", attempt: 1, created_at: IV.start, updated_at: IV.start,
    reason: null, case_id: "case-1", kind: "investigation.single_source", error_code: null, cancel_requested: false,
    windows_committed: 3, windows_total: 4,
    plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a", "subj-b"], interval: IV,
            source_ids: ["src-1"], modules: ["core"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" },
  };
}
const TIMELINE = { job_id: "job-1", state: "available", interval: IV, source_ids: ["src-1"], days: [] };

function node(node_id: string, kind: GraphNode["kind"], label: string, over: Partial<GraphNode> = {}): GraphNode {
  return { node_id, kind, label, first_seen: "2026-01-02T00:00:00Z", last_seen: "2026-01-03T00:00:00Z", records: 2, account_types: [],
           ownership: null, accounts: [], other_identities: 0, unattributed_records: 0, ...over };
}
function edge(edge_id: string, kind: GraphEdge["kind"], source: string, target: string, start: string, end: string, over: Partial<GraphEdge> = {}): GraphEdge {
  return { edge_id, kind, source, target, period: { start, end }, source_ids: ["src-1"], lineages: ["src-1"], records: 2,
           refs: [{ source_id: "src-1", source_event_id: `ev-${edge_id}`, raw_locator: null }], refs_truncated: false,
           basis: "direct_subject_reference", authorities: [], ambiguous: false, note: null, ...over };
}
function hood(anchor: string | null, nodes: GraphNode[], edges: GraphEdge[], trunc: Partial<Neighborhood["truncation"]> = {}): Neighborhood {
  const labels = new Map(nodes.map((n) => [n.node_id, n.label]));
  return {
    anchor, depth: 1, kinds: null, nodes, edges,
    shared_infrastructure: nodes.filter((n) => n.ownership === "shared" || n.ownership === "sequential").map((n) => ({
      node_id: n.node_id, kind: n.kind, ownership: n.ownership!, accounts: n.accounts, other_identities: n.other_identities,
      overlap: n.ownership === "shared" ? { start: "2026-01-02T00:00:00Z", end: "2026-01-02T06:00:00Z" } : null, label: SHARED })),
    truncation: { retrieval: false, neighbors_omitted: 0, nodes_omitted: 0, depth_limited: 0, ...trunc },
    table: {
      nodes: nodes.map((n) => ({ node_id: n.node_id, kind: n.kind, label: n.label, first_seen: n.first_seen, last_seen: n.last_seen,
                                 records: n.records, ownership: n.ownership, other_identities: n.other_identities })),
      edges: edges.map((e) => ({ edge_id: e.edge_id, kind: e.kind, source: e.source, source_label: labels.get(e.source) ?? null, target: e.target,
                                 target_label: labels.get(e.target) ?? null, start: e.period.start, end: e.period.end, records: e.records,
                                 sources: e.source_ids.join(","), lineages: e.lineages.length, basis: e.basis, ambiguous: e.ambiguous })),
    },
    inputs: { sources: [{ source_id: "src-1", state: "complete", reason: null, rows: 4, withheld: 0 }], rows: 4, correlation_summaries: 0, aigov_review: false },
    statement: "Edges state what records show.",
  };
}

const A = node("acct:subj-a", "account", "subj-a");
const B = node("acct:subj-b", "account", "subj-b");
const DEV = node("dev:d1", "device", "dev-x", { ownership: "shared", accounts: ["acct:subj-a", "acct:subj-b"], other_identities: 2 });
const RES = node("res:r1", "resource", "res-y", { ownership: "single", accounts: ["acct:subj-a"] });
const E1 = edge("e:1", "used_on", A.node_id, DEV.node_id, "2026-01-02T00:00:00Z", "2026-01-02T06:00:00Z", { ambiguous: true });
const E2 = edge("e:2", "used_on", B.node_id, DEV.node_id, "2026-01-02T01:00:00Z", "2026-01-02T05:00:00Z", { ambiguous: true });
const E3 = edge("e:3", "accessed", A.node_id, RES.node_id, "2026-01-04T10:00:00Z", "2026-01-04T11:00:00Z");
const ROOT = hood(null, [A, B, DEV, RES], [E1, E2, E3], { neighbors_omitted: 2, nodes_omitted: 1 });

const OBS = node("obs:o1", "observation", "obs-1");
const E4 = edge("e:4", "names_resource", OBS.node_id, RES.node_id, "2026-01-04T10:30:00Z", "2026-01-04T10:31:00Z", { basis: "same_record" });
const EXPANDED = hood(RES.node_id, [RES, A, OBS], [E3, E4], { neighbors_omitted: 3, nodes_omitted: 0, depth_limited: 1 });

const view = (g: Neighborhood): GraphView => ({ job_id: "job-1", state: "available", reason: null, graph: g });

function stub(extra: Parameters<typeof stubApi>[0] = {}, modules = [core, graphMod]) {
  return stubApi({
    "/modules": { body: modulesResponse(modules) },
    [J]: { body: runBody() },
    [`${J}/progress`]: { body: { job_id: "job-1", state: "complete", test: true, windows_committed: 3, windows_total: 4, usage: {}, error_code: null, cancel_requested: false, reason: null } },
    [`${J}/timeline`]: { body: TIMELINE },
    [`${J}/graph?depth=1`]: { body: view(ROOT) },
    ...extra,
  });
}

async function openGraph() {
  renderAt(J);
  await userEvent.click(await screen.findByRole("tab", { name: "Relationships" }));
  await screen.findByRole("group", { name: /Relationship graph: 4 nodes, 3 edges/ });
}

// --- pure model ---------------------------------------------------------------------------------------------

describe("graph model", () => {
  it("merges expansions by id and keeps each answer's truncation apart", () => {
    const g = merge(initial(ROOT), EXPANDED);
    expect(g.nodes.map((n) => n.node_id).sort()).toEqual(["acct:subj-a", "acct:subj-b", "dev:d1", "obs:o1", "res:r1"]);
    expect(g.edges).toHaveLength(4);
    expect(g.nodeRows).toHaveLength(g.nodes.length);
    expect(g.edgeRows).toHaveLength(g.edges.length);
    expect(g.expansions.map((x) => [x.truncation.neighbors_omitted, x.truncation.nodes_omitted])).toEqual([[2, 1], [3, 0]]);
  });

  it("finds the shortest path over loaded edges only", () => {
    expect(shortestPath(ROOT.edges, B.node_id, RES.node_id)!.map((e) => e.edge_id)).toEqual(["e:2", "e:1", "e:3"]);
    expect(shortestPath(ROOT.edges, B.node_id, OBS.node_id)).toBeNull();
  });

  it("lists common devices and resources of two accounts", () => {
    const common = commonResources(initial(ROOT), A.node_id, B.node_id);
    expect(common.map((c) => c.node.node_id)).toEqual(["dev:d1"]);
    expect(common[0]!.shared?.label).toBe(SHARED);
  });

  it("filters edges by a time window over their periods", () => {
    const v = visible(initial(ROOT), { start: Date.parse("2026-01-04T00:00:00Z"), end: Date.parse("2026-01-05T00:00:00Z") });
    expect(v.edges.map((e) => e.edge_id)).toEqual(["e:3"]);
  });
});

// --- tab ----------------------------------------------------------------------------------------------------

describe("relationships tab", () => {
  it("expands a node through the API and reports neighbors and nodes omitted separately", async () => {
    const fn = stub({ [`${J}/graph/node/res%3Ar1?depth=1`]: { body: view(EXPANDED) } });
    await openGraph();
    const first = screen.getAllByRole("listitem").find((li) => li.getAttribute("data-truncation") === "0")!;
    expect(within(first).getByTestId("neighbors-omitted").textContent).toBe("2 neighbor edges not followed (per-node cap)");
    expect(within(first).getByTestId("nodes-omitted").textContent).toBe("1 nodes not added (node cap)");
    const nodes = screen.getByRole("table", { name: "Graph nodes (4)" });
    const row = within(nodes).getByText("res-y").closest("tr")!;
    await userEvent.click(within(row).getByRole("button", { name: "Expand" }));
    await screen.findByRole("group", { name: /Relationship graph: 5 nodes, 4 edges/ });
    expect(fn.mock.calls.some(([u]) => String(u) === `/api/v1${J}/graph/node/res%3Ar1?depth=1`)).toBe(true);
    const second = screen.getAllByRole("listitem").find((li) => li.getAttribute("data-truncation") === "1")!;
    expect(second.textContent).toContain("Neighborhood of Resource res-y");
    expect(within(second).getByTestId("neighbors-omitted").textContent).toBe("3 neighbor edges not followed (per-node cap)");
    expect(within(second).getByTestId("nodes-omitted").textContent).toBe("0 nodes not added (node cap)");
  });

  it("shows no graph data when the run is not in the analyst's cases (404)", async () => {
    stub({ [`${J}/graph?depth=1`]: { status: 404, body: { code: "not_found", message: "not found" } } });
    renderAt(J);
    await userEvent.click(await screen.findByRole("tab", { name: "Relationships" }));
    expect(await screen.findByText(/the run is not in your cases\. Nothing is shown\./)).toBeTruthy();
    expect(screen.queryByRole("group", { name: /Relationship graph/ })).toBeNull();
    expect(screen.queryByRole("table", { name: /Graph nodes/ })).toBeNull();
  });

  it("reports an expansion refused with 404 and adds nothing", async () => {
    stub({ [`${J}/graph/node/res%3Ar1?depth=1`]: { status: 404, body: { code: "node_not_found", message: "no such node" } } });
    await openGraph();
    const row = within(screen.getByRole("table", { name: "Graph nodes (4)" })).getByText("res-y").closest("tr")!;
    await userEvent.click(within(row).getByRole("button", { name: "Expand" }));
    expect(await screen.findByText(/Expanding Resource res-y: Not found in this run.s graph/)).toBeTruthy();
    expect(screen.getByRole("group", { name: /Relationship graph: 4 nodes, 3 edges/ })).toBeTruthy();
  });

  it("labels common resources of two accounts as shared infrastructure, not collaboration", async () => {
    stub();
    await openGraph();
    const panel = screen.getByRole("region", { name: "Common resources of two accounts" });
    expect(within(panel).getByRole("note").textContent).toContain(SHARED);
    const list = within(panel).getByRole("list", { name: "Common devices and resources" });
    expect(within(list).getByText("Device dev-x")).toBeTruthy();
    expect(within(list).getByText(SHARED)).toBeTruthy();
    expect(list.textContent).toContain("2 identities outside the run (count only)");
    // No account-to-account edge is drawn: only the server's edges exist.
    const svg = screen.getByRole("group", { name: /Relationship graph/ });
    expect(svg.querySelectorAll("[data-edge]")).toHaveLength(3);
  });

  it("computes a path within the loaded graph and lists its edges with periods, sources and basis", async () => {
    stub();
    await openGraph();
    const panel = screen.getByRole("region", { name: "Path within loaded graph" });
    await userEvent.selectOptions(within(panel).getByLabelText("From"), B.node_id);
    await userEvent.selectOptions(within(panel).getByLabelText("To"), RES.node_id);
    const steps = within(within(panel).getByRole("list", { name: "Path edges" })).getAllByRole("listitem");
    expect(steps).toHaveLength(3);
    expect(steps[2]!.textContent).toContain("Account subj-a accessed Resource res-y");
    expect(steps[2]!.textContent).toContain("2026-01-04 10:00:00 to 2026-01-04 11:00:00 UTC");
    expect(steps[2]!.textContent).toContain("sources src-1");
    expect(steps[2]!.textContent).toContain("basis: source names the approved subject");
    expect(document.querySelectorAll(".gr-edge.is-path")).toHaveLength(3);
  });

  it("keeps the tables equivalent to the drawing, also in tables-only view", async () => {
    stub();
    await openGraph();
    const svg = screen.getByRole("group", { name: /Relationship graph/ });
    const nodes = screen.getByRole("table", { name: "Graph nodes (4)" });
    const edges = screen.getByRole("table", { name: "Graph edges (3)" });
    expect(within(nodes).getAllByRole("row").length - 1).toBe(svg.querySelectorAll("[data-node]").length);
    expect(within(edges).getAllByRole("row").length - 1).toBe(svg.querySelectorAll("[data-edge]").length);
    await userEvent.click(screen.getByRole("button", { name: "Tables only" }));
    expect(screen.queryByRole("group", { name: /Relationship graph/ })).toBeNull();
    expect(screen.getByRole("table", { name: "Graph edges (3)" })).toBeTruthy();
  });

  it("moves the synchronized timeline window to a selected edge and filters the graph by that window", async () => {
    stub();
    await openGraph();
    const row = within(screen.getByRole("table", { name: "Graph edges (3)" })).getByText("accessed").closest("tr")!;
    await userEvent.click(within(row).getByRole("button", { name: "Details" }));
    expect(screen.getByTestId("edge-period").textContent).toContain("2026-01-04 10:00:00 to 2026-01-04 11:00:00 UTC");
    expect(screen.getByTestId("gr-window").textContent).toBe("2026-01-04 10:00:00 to 2026-01-04 11:00:00 UTC");
    const explorer = await screen.findByRole("group", { name: /^Explorer timeline, 2026-01-04 10:00/ });
    expect(explorer).toBeTruthy();
    await userEvent.click(screen.getByLabelText("Show only edges active in this window"));
    await screen.findByRole("group", { name: /Relationship graph: 3 nodes, 1 edge\./ });
    expect(screen.getByRole("table", { name: "Graph edges (1)" })).toBeTruthy();
    // Open the evidence of the edge in the drawer.
    await userEvent.click(screen.getByRole("button", { name: "Open evidence (1)" }));
    expect(screen.getByRole("complementary", { name: /Evidence: Account subj-a accessed Resource res-y/ })).toBeTruthy();
  });

  it("has no relationships tab without the graph module and the timeline still works", async () => {
    const fn = stub({}, [core, mod("graph", { status: "disabled", ui_routes: ["/graph"] })]);
    renderAt(J);
    await screen.findByRole("tab", { name: "Timeline" });
    expect(screen.queryByRole("tab", { name: "Relationships" })).toBeNull();
    expect(await screen.findByRole("region", { name: "Explorer for subj-a" })).toBeTruthy();
    await waitFor(() => expect(fn.mock.calls.some(([u]) => String(u).endsWith(`${J}/timeline`))).toBe(true));
    expect(fn.mock.calls.some(([u]) => String(u).includes("/graph"))).toBe(false);
  });
});
