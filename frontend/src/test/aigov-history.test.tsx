// 12C: AI governance history tabs. Exceptions with expiry labels and the request form, provenance changes, agent
// tool activity (tool names as plain text) and the AI timeline with explicit gaps. Structural, API-shaped fixtures.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { AgentActivityView, AigovException, AigovView, HistoryView, TimelineView } from "../api/aigov";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const aig = mod("ai_governance", { ui_routes: ["/ai-governance"] });
const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-11T00:00:00Z" };
const URL_AIG = "/investigations/job-1/ai-governance";
const MODEL = { catalog_id: "cat-b1", model: "model-b", version: "v1", sha256: null, route: null };
const STATES = { authorized: "unknown", transferred: "unknown", present: "observed", executed: "unknown", remotely_invoked: "unknown" } as const;
const BASIS = { authorized: "grants_not_loaded", transferred: "incomplete_coverage:src-repo", present: "observed",
                executed: "incomplete_coverage:src-proc", remotely_invoked: "no_source_configured" };
const SUMMARY = { subject_id: "subj-a", identity_kinds: ["user"], model: MODEL, states: STATES, basis: BASIS };

const VIEW = {
  job_id: "job-1", state: "available", reason: null, computed_at: "2026-01-12T00:00:00Z", computed_by: "user-a",
  stored: { review: { interval: IV, catalog_version: "cat-snap-1", observation_mapping: "obs:1", evidence: [], summaries: [SUMMARY],
                      counts: { rows_in_scope: 3, classified_rows: 2, unclassified_rows: 1, unresolved_rows: 0 } },
            references: [], reads: [], config_version: "obs:1" },
  summaries: [{ model_key: "cat:cat-b1", summary: SUMMARY }], explanations: [],
} as unknown as AigovView;

function exc(over: Partial<AigovException>): AigovException {
  return { exception_id: "aie-1", case_id: "case-1", job_id: "job-1", subject_id: "subj-a", model_key: "cat:cat-b1", model: MODEL,
    reference: "exc-ref-1", reason: "reason-x", effective_from: "2026-01-01T00:00:00Z", effective_to: "2026-01-03T00:00:00Z",
    state: "approved", status: "expired", overlaps_run: true, requested_by: "user-a", requested_at: "2026-01-12T00:00:00Z",
    decided_by: "approver-1", decided_at: "2026-01-12T01:00:00Z", decision_note: null, ...over };
}

const HISTORY: HistoryView = {
  job_id: "job-1", state: "available", reason: null, statement: "Context only.",
  exceptions: [exc({}), exc({ exception_id: "aie-2", reference: "exc-ref-2", state: "requested", status: "requested", decided_by: null })],
  provenance: { state: "available", catalog_ids: ["cat-b1"],
    snapshots: [{ digest: "d1", version: "cat-snap-1", first_loaded_at: "2026-01-12T00:00:00Z", used_by_review: false },
                { digest: "d2", version: "cat-snap-2", first_loaded_at: "2026-01-13T00:00:00Z", used_by_review: true }],
    changes: [{ catalog_id: "cat-b1", field: "approval_status", before: "status-a", after: "status-z", from_version: "cat-snap-1",
                to_version: "cat-snap-2", from_digest: "d1", to_digest: "d2", from_loaded_at: "2026-01-12T00:00:00Z",
                to_loaded_at: "2026-01-13T00:00:00Z" }] },
};

const TOOL = "<img src=x onerror=alert(1)>";
const ACTIVITY: AgentActivityView = {
  job_id: "job-1", state: "available", reason: null, statement: "Counts are records read.",
  reads: [{ source_id: "src-1", state: "complete", reason: null, rows: 3, withheld: 0 }],
  activity: { interval: IV, observation_mapping: "obs:1", sources: ["src-1"], rules_configured: true, rows_in_scope: 3, tool_rows: 2,
    items: [{ subject_id: "subj-g", identity_kind: "delegated_agent", resolution_status: "resolved", on_behalf_of: ["subj-a"],
              tool_category: "cat-tool", tool: TOOL, tool_truncated: false, first_seen: "2026-01-04T10:00:00Z",
              last_seen: "2026-01-04T11:00:00Z", record_count: 2,
              provenance: { source_id: "src-1", rule_id: "t-1", observation_mapping: "obs:1", event_mapping_versions: [], refs: [],
                            refs_truncated: false, authority: null, grant: null, via_group: null } }],
    agents: [{ subject_id: "subj-g", identity_kind: "delegated_agent", on_behalf_of: ["subj-a"],
               categories: [{ tool_category: "cat-tool", record_count: 2 }], record_count: 2,
               first_seen: "2026-01-04T10:00:00Z", last_seen: "2026-01-04T11:00:00Z" }] },
};

const TIMELINE: TimelineView = {
  job_id: "job-1", state: "available", reason: null, model_key: "cat:cat-b1", reads: [], exceptions: [exc({})], explanations: [],
  correlation: { state: "module_unavailable", links: [] }, summaries: { state: "module_unavailable", items: [] },
  timeline: {
    subject_id: "subj-a", model: MODEL, interval: IV, authorized: "unknown", authorized_basis: "grants_not_loaded", grants: [],
    stages: [
      { stage: "transferred", value: "unknown", basis: "incomplete_coverage:src-repo", first_seen: null, last_seen: null, record_count: null, sources: [] },
      { stage: "present", value: "observed", basis: "observed", first_seen: "2026-01-04T10:00:00Z", last_seen: "2026-01-04T11:00:00Z", record_count: 2, sources: ["src-1"] },
      { stage: "executed", value: "unknown", basis: "incomplete_coverage:src-proc", first_seen: null, last_seen: null, record_count: null, sources: [] },
      { stage: "remotely_invoked", value: "not_observed", basis: "covered:src-gw", first_seen: null, last_seen: null, record_count: null, sources: [] },
    ],
    entries: [{ stage: "present", at: "2026-01-04T10:00:00Z", until: "2026-01-04T11:00:00Z", identity_kind: "user", on_behalf_of: [],
                record_count: 2, source_id: "src-1", rule_id: "r-file", match_basis: "name_version", device_ref: null, runtime: null,
                refs: [], refs_truncated: false }],
    order: ["present"], order_note: "one_stage",
    gaps: [{ stage: "transferred", value: "unknown", basis: "incomplete_coverage:src-repo" },
           { stage: "executed", value: "unknown", basis: "incomplete_coverage:src-proc" },
           { stage: "remotely_invoked", value: "not_observed", basis: "covered:src-gw" }],
    statement: "Ordered by record time only.",
  },
};

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, aig]) }, "/ai-governance/catalog": { body: { state: "config_unset", catalog_version: null, reference: null, entries: [] } },
    "/investigations": { body: [] }, [`GET ${URL_AIG}`]: { body: VIEW }, [`GET ${URL_AIG}/history`]: { body: HISTORY },
    [`GET ${URL_AIG}/agent-activity`]: { body: ACTIVITY },
    [`GET ${URL_AIG}/ai-timeline?subject=subj-a&model=cat%3Acat-b1`]: { body: TIMELINE }, ...extra,
  });
}

async function openTab(name: string) {
  renderAt("/ai-governance?job=job-1");
  await screen.findByRole("table", { name: "Local models by subject and model" });
  await userEvent.click(screen.getByRole("tab", { name }));
}

describe("AI governance history", () => {
  it("lists exceptions with expiry labelled and sends a request for approval", async () => {
    let sent: unknown = null;
    stub({ [`POST ${URL_AIG}/exceptions`]: (init) => {
      sent = JSON.parse(String(init!.body));
      return { status: 201, body: exc({ exception_id: "aie-3", reference: "exc-ref-3", state: "requested", status: "requested", decided_by: null }) };
    } });
    await openTab("Exceptions");
    const table = await screen.findByRole("table", { name: "Exceptions" });
    expect(within(table).getByText("Approved, expired")).toBeTruthy();
    expect(within(table).getByText("Awaiting approval")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Request exception" }));
    expect(screen.getByText(/Give the subject and model, reference, reason and start date/)).toBeTruthy();
    expect(sent).toBeNull();
    await userEvent.type(screen.getByLabelText("Exception reference"), "exc-ref-3");
    await userEvent.type(screen.getByLabelText("Reason"), "reason-y");
    await userEvent.type(screen.getByLabelText("Effective from (UTC date)"), "2026-01-02");
    await userEvent.click(screen.getByRole("button", { name: "Request exception" }));
    await waitFor(() => expect(within(screen.getByRole("table", { name: "Exceptions" })).getByText("exc-ref-3")).toBeTruthy());
    expect(sent).toEqual({ subject_id: "subj-a", model_key: "cat:cat-b1", reference: "exc-ref-3", reason: "reason-y",
                           effective_from: "2026-01-02T00:00:00.000Z", effective_to: null });
  });

  it("shows provenance changes with their dates", async () => {
    stub();
    await openTab("Provenance changes");
    const table = await screen.findByRole("table", { name: "Provenance changes" });
    expect(within(table).getByText("Approval status")).toBeTruthy();
    expect(within(table).getByText("status-z")).toBeTruthy();
    expect(within(table).getByText("cat-snap-1 → cat-snap-2")).toBeTruthy();
  });

  it("summarizes agent tool activity and renders tool names as text", async () => {
    stub();
    await openTab("Agent activity");
    const agents = await screen.findByRole("table", { name: "Agent tool activity by identity" });
    expect(within(agents).getByText("cat-tool: 2")).toBeTruthy();
    expect(within(agents).getByText("subj-a")).toBeTruthy();
    const tools = screen.getByRole("table", { name: "Tool invocations" });
    expect(within(tools).getByText(TOOL)).toBeTruthy();
    expect(tools.querySelector("img")).toBeNull();
  });

  it("orders the AI timeline by time and keeps gaps explicit", async () => {
    stub();
    await openTab("AI timeline");
    const table = await screen.findByRole("table", { name: "AI activity timeline" });
    expect(within(table).getByText("Present")).toBeTruthy();
    const stages = screen.getByRole("list", { name: "Stages in listed order" });
    expect(stages.querySelector('[data-stage="executed"]')!.getAttribute("data-value")).toBe("unknown");
    expect(stages.querySelector('[data-stage="remotely_invoked"]')!.getAttribute("data-value")).toBe("not_observed");
    expect(screen.getByText("Only one stage has records.")).toBeTruthy();
    expect(screen.getByText(/Gaps: Transferred unknown; Executed unknown; Remotely invoked not observed/)).toBeTruthy();
    expect(screen.getAllByText("correlation module unavailable").length).toBe(2);
  });
});
