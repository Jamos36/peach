// 12B: AI governance page. State cells as returned (never inferred), identity chips, match strength, the
// artifact-only row, the explanation form and the module gate. Structural, API-shaped fixtures only (see AGENTS.md).
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { AIEvidence, AigovView, AISummary, Explanation } from "../api/aigov";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const aig = mod("ai_governance", { ui_routes: ["/ai-governance"] });
const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-11T00:00:00Z" };
const URL_AIG = "/investigations/job-1/ai-governance";

const catModel = (id: string, model: string) => ({ catalog_id: id, model, version: "v1", sha256: null, route: null });
const states = (over: Partial<AISummary["states"]>): AISummary["states"] =>
  ({ authorized: "unknown", transferred: "unknown", present: "unknown", executed: "unknown", remotely_invoked: "unknown", ...over });
const basis = (over: Partial<AISummary["basis"]>): AISummary["basis"] => ({
  authorized: "grants_not_loaded", transferred: "incomplete_coverage:src-repo", present: "no_source_configured",
  executed: "incomplete_coverage:src-proc", remotely_invoked: "no_source_configured", ...over,
});

function ev(over: Partial<AIEvidence>): AIEvidence {
  return {
    state: "present", subject_id: "subj-a", identity_kind: "user", resolution_status: "resolved", on_behalf_of: [],
    model: catModel("cat-b1", "model-b"), observed: { sha256: null, model: "model-b", version: "v1", route: null },
    match_basis: "name_version", match_strength: "weak", hash_conflict: false, candidates: [], category: "file",
    device_ref: "dev-1", runtime: null, first_seen: "2026-01-04T10:00:00Z", last_seen: "2026-01-04T11:00:00Z",
    record_count: 2, effective: null,
    provenance: { source_id: "src-1", rule_id: "r-file", observation_mapping: "obs:1", event_mapping_versions: ["1"],
                  refs: [{ source_id: "src-1", source_event_id: "eid-0", raw_locator: null }], refs_truncated: false,
                  authority: null, grant: null, via_group: null },
    ...over,
  };
}

const ARTIFACT = { model_key: "cat:cat-b1", summary: {
  subject_id: "subj-a", identity_kinds: ["user"], model: catModel("cat-b1", "model-b"),
  states: states({ present: "observed", authorized: "not_observed" }),
  basis: basis({ present: "observed", authorized: "grants_loaded" }),
} } as const;
const AGENT = { model_key: "cat:cat-h1", summary: {
  subject_id: "subj-g", identity_kinds: ["delegated_agent"], model: catModel("cat-h1", "model-h"),
  states: states({ remotely_invoked: "observed", present: "not_observed" }),
  basis: basis({ remotely_invoked: "observed", present: "covered:src-1" }),
} } as const;
const SERVICE = { model_key: "cat:cat-s1", summary: {
  subject_id: "subj-s", identity_kinds: ["service"], model: catModel("cat-s1", "model-s"),
  states: states({ executed: "observed" }), basis: basis({ executed: "observed" }),
} } as const;

const EVIDENCE: AIEvidence[] = [
  ev({}),
  ev({ state: "remotely_invoked", subject_id: "subj-g", identity_kind: "delegated_agent", on_behalf_of: ["subj-a"],
       model: catModel("cat-h1", "model-h"), match_basis: "route", match_strength: "strong", category: "gateway", device_ref: null }),
  ev({ state: "executed", subject_id: "subj-s", identity_kind: "service", model: catModel("cat-s1", "model-s"),
       match_basis: "hash", match_strength: "strong", category: "process", runtime: "rt-a" }),
  ev({ subject_id: null, identity_kind: "unresolved", resolution_status: "unknown_alias", device_ref: "dev-2" }),
  ev({ state: "authorized", identity_kind: null, model: catModel("cat-c1", "model-c"), match_basis: "grant", match_strength: "strong",
       effective: { start: "2026-01-01T00:00:00Z", end: "2026-01-11T00:00:00Z" }, first_seen: null, last_seen: null, record_count: null,
       provenance: { source_id: null, rule_id: null, observation_mapping: null, event_mapping_versions: [], refs: [], refs_truncated: false,
                     authority: "auth-g", via_group: null, grant: { principal: "subj-a", principal_kind: "subject", target_kind: "model",
                     target: "cat-c1", effective_from: "2026-01-01T00:00:00Z", effective_to: null, authority: "auth-g" } } }),
];

function view(over: Partial<AigovView> = {}): AigovView {
  return {
    job_id: "job-1", state: "available", reason: null, computed_at: "2026-01-12T00:00:00Z", computed_by: "user-a",
    stored: {
      review: { interval: IV, catalog_version: "cat-snap-1", observation_mapping: "obs:1", evidence: EVIDENCE,
                summaries: [ARTIFACT.summary, AGENT.summary, SERVICE.summary] as unknown as AISummary[],
                counts: { rows_in_scope: 5, classified_rows: 4, unclassified_rows: 1, unresolved_rows: 1 } },
      references: [{ record: "catalog", state: "loaded", reason: null, mapping_version: "map-catalog:1", loaded: 2, rejected: {} },
                   { record: "grant", state: "loaded", reason: null, mapping_version: "map-grant:1", loaded: 1, rejected: {} },
                   { record: "delegation", state: "not_configured", reason: null, mapping_version: null, loaded: null, rejected: {} }],
      reads: [{ source_id: "src-1", state: "complete", reason: null, rows: 5, withheld: 0 }], config_version: "obs:1",
    },
    summaries: [ARTIFACT, AGENT, SERVICE] as unknown as AigovView["summaries"],
    explanations: [],
    ...over,
  };
}

const CATALOG = { state: "available", catalog_version: "cat-snap-1", reference: null, entries: [
  { catalog_id: "cat-b1", model: "model-b", version: "v1", sha256: ["aaaaaaaaaaaaaaaa"], repository: "repo-1", routes: [],
    approval_status: "status-a", license: null, authority: "auth-cat" },
] };
const RUNS = [{ job_id: "job-1", created_at: "2026-01-12T00:00:00Z", plan: { subject_ids: ["subj-a"], source_ids: ["src-1"] } }];

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, aig]) }, "/ai-governance/catalog": { body: CATALOG },
    "/investigations": { body: RUNS }, [`GET ${URL_AIG}`]: { body: view() }, ...extra,
  });
}

async function open() {
  renderAt("/ai-governance?job=job-1");
  return screen.findByRole("table", { name: "Local models by subject and model" });
}

function rowOf(table: HTMLElement, text: string): HTMLElement {
  return within(table).getAllByRole("row").find((r) => r.textContent!.includes(text))!;
}

describe("AI governance", () => {
  it("states that presence alone shows neither downloader nor execution and lists the catalog inventory", async () => {
    stub();
    renderAt("/ai-governance");
    expect(await screen.findByText(/does not show who downloaded it or whether it ran/)).toBeTruthy();
    const inv = await screen.findByRole("table", { name: "Model inventory" });
    expect(within(inv).getByText("status-a")).toBeTruthy();
    expect(screen.getByRole("combobox", { name: "Investigation" })).toBeTruthy();
  });

  it("shows a model artifact alone as present only: download and execution stay as the server returned them", async () => {
    stub();
    const table = await open();
    const row = rowOf(table, "subj-a");
    const cells = within(row).getAllByRole("cell");
    const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    const present = cells[headers.indexOf("Present")]!, executed = cells[headers.indexOf("Executed")]!;
    expect(present.querySelector("[data-value]")!.getAttribute("data-value")).toBe("observed");
    expect(executed.querySelector("[data-value]")!.getAttribute("data-value")).toBe("unknown");
    expect(executed.textContent).toMatch(/not every source able to see it was examined.*src-proc/);
    expect(within(row).getByText("Weak: name and version")).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: "Downloads" }));
    const dl = await screen.findByRole("table", { name: "Downloads by subject and model" });
    const t = within(rowOf(dl, "subj-a")).getAllByRole("cell")[within(dl).getAllByRole("columnheader").map((h) => h.textContent).indexOf("Transferred")]!;
    expect(t.querySelector("[data-value]")!.getAttribute("data-value")).toBe("unknown");
    expect(screen.getByText(/No transferred evidence in the records read/)).toBeTruthy();
  });

  it("moves between panels with the arrow keys, one tab stop for the tab list (21B)", async () => {
    stub();
    await open();
    const local = screen.getByRole("tab", { name: "Local models" });
    expect(local.getAttribute("tabindex")).toBe("0");
    expect(screen.getByRole("tab", { name: "Downloads" }).getAttribute("tabindex")).toBe("-1");
    local.focus();
    await userEvent.keyboard("{ArrowRight}");
    const dl = screen.getByRole("tab", { name: "Downloads" });
    expect(document.activeElement).toBe(dl);
    expect(dl.getAttribute("aria-selected")).toBe("true");
    expect(await screen.findByRole("table", { name: "Downloads by subject and model" })).toBeTruthy();
    await userEvent.keyboard("{ArrowLeft}{ArrowLeft}");
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: "AI timeline" }));
  });

  it("distinguishes user, service, delegated agent and unresolved identities", async () => {
    stub();
    const table = await open();
    expect(within(rowOf(table, "subj-a")).getByText("User")).toBeTruthy();
    expect(within(rowOf(table, "subj-s")).getByText("Service account")).toBeTruthy();
    expect(within(rowOf(table, "subj-g")).getByText("Delegated agent acting for subj-a")).toBeTruthy();
    expect(within(rowOf(table, "subj-g")).getByText("Not observed (covered)")).toBeTruthy();
    const evidence = screen.getByRole("table", { name: "Local models evidence" });
    expect(within(evidence).getByText("Unresolved: unknown_alias")).toBeTruthy();
    expect(within(rowOf(evidence, "rt-a")).getByText("Strong: hash")).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: "Inference" }));
    const inf = await screen.findByRole("table", { name: "Inference evidence" });
    expect(within(inf).getByText("Strong: route")).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: "Access history" }));
    const access = await screen.findByRole("table", { name: "Access history" });
    expect(within(access).getByText("model cat-c1")).toBeTruthy();
  });

  it("records an explanation beside the evidence without changing any state", async () => {
    let sent: unknown = null;
    const saved: Explanation = { explanation_id: "aix-1", job_id: "job-1", subject_id: "subj-a", model_key: "cat:cat-b1",
      model: catModel("cat-b1", "model-b"), kind: "approved_local_development", reference: "ticket-1", note: null, author: "user-a",
      created_at: "2026-01-12T01:00:00Z" };
    stub({ [`POST ${URL_AIG}/explanations`]: (init) => { sent = JSON.parse(String(init!.body)); return { status: 201, body: saved }; } });
    const table = await open();
    await userEvent.click(within(rowOf(table, "subj-a")).getByRole("button", { name: /Record explanation for subj-a/ }));
    const form = screen.getByRole("form", { name: /Record explanation: subj-a/ });
    await userEvent.click(within(form).getByRole("button", { name: "Save explanation" }));
    expect(within(form).getByText("Give the approval or ticket reference.")).toBeTruthy();
    expect(sent).toBeNull();
    await userEvent.type(within(form).getByLabelText(/Reference/), "ticket-1");
    await userEvent.click(within(form).getByRole("button", { name: "Save explanation" }));
    await waitFor(() => expect(screen.queryByRole("form")).toBeNull());
    expect(sent).toEqual({ subject_id: "subj-a", model_key: "cat:cat-b1", kind: "approved_local_development", reference: "ticket-1" });
    const row = rowOf(screen.getByRole("table", { name: "Local models by subject and model" }), "subj-a");
    expect(within(row).getByText("Approved local development")).toBeTruthy();
    expect(within(row).getByText("ticket-1")).toBeTruthy();
    expect(row.querySelectorAll('[data-value="observed"]').length).toBe(1); // still present only
  });

  it("reports not run, config unset and runs a review on request", async () => {
    stub({ [`GET ${URL_AIG}`]: { body: view({ state: "not_run", stored: null, summaries: [] }) },
           [`POST ${URL_AIG}`]: { body: view() } });
    renderAt("/ai-governance?job=job-1");
    expect(await screen.findByText(/No AI governance review has been run/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Run review" }));
    expect(await screen.findByRole("table", { name: "Local models by subject and model" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Re-run review" })).toBeTruthy();
  });

  it("does not mount when the module is unavailable", async () => {
    stubApi({ "/modules": { body: modulesResponse([core, mod("ai_governance", { status: "disabled", ui_routes: ["/ai-governance"] })]) } });
    renderAt("/ai-governance");
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByText(/does not show who downloaded it/)).toBeNull();
  });
});
