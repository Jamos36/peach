// 15D: visual rule and workflow editors. The editor builds definition JSON from typed fields, shows the server's
// issues at their paths, shows workflow cycles, opens model suggestions as testable drafts and displays replay
// metrics with a table alternative. Structural, API-shaped fixtures only (see AGENTS.md).
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Catalog, Revision, RevisionMetrics, RuleDefinition, ValidationView } from "../api/rules";
import { emptyRule, fromDefinition, toDefinition, toWorkflowDefinition, updateAt, jsonPath, emptyFact, newStep } from "../pages/rules/model";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const rulesMod = mod("rules", { ui_routes: ["/rules"] });

const CATALOG: Catalog = {
  kinds: [
    { kind: "deviation", capability: "analytics.baseline", available: true,
      fields: { source: "str", feature: "str", robust_z: "num", label: "str" } },
    { kind: "candidate", capability: "discovery.windows", available: true, fields: { isolated: "bool", robust_z: "num" } },
    { kind: "command", capability: "commands.parse", available: false, fields: { family: "str", flags: "list" } },
  ],
  operators: { num: ["abs_gte", "eq", "gt", "gte", "lt", "lte", "ne"], str: ["eq", "in", "ne"], bool: ["eq"], list: ["contains"] },
  judgment_available: true,
  step_types: [
    { type: "rule_match", capability: "rules.versioned", available: true },
    { type: "enrich_correlation", capability: "correlation.history", available: true },
    { type: "enrich_summary", capability: "correlation.history", available: true },
    { type: "model_review", capability: "inference.model", available: true },
    { type: "route_queue", capability: "alerts.manual", available: true },
  ],
  sources: [{ source_id: "src-1", name: "source-1" }],
  analyst_minutes_configured: false,
};

const DEF: RuleDefinition = {
  name: "rule-1", description: "", dedup_by: ["subject", "day"], cooldown_days: 1, severity_hint: "medium", judgment: null,
  techniques: [], condition: { type: "fact", kind: "deviation", min_count: 1, where: [{ field: "robust_z", op: "abs_gte", value: 4 }] },
};

function revision(over: Partial<Revision> = {}): Revision {
  return {
    rule_id: "rul-1", revision: 1, content_hash: `sha256:${"a".repeat(64)}`, definition: DEF, origin: "analyst", state: "draft",
    author: "user-1", created_at: "2026-01-01T00:00:00Z", proposed_at: null, approvals: [], ...over,
  };
}

const APPROVER = { user_id: "user-9", username: "approver-1", roles: ["approver"],
  permissions: ["rules.approve", "rules.pause", "rules.read", "rules.rollout"] };

const OK: ValidationView = { valid: true, issues: [], content_hash: `sha256:${"b".repeat(64)}` };

/** Signed in as an analyst (rules.write) unless a test overrides /auth/me. */
function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/auth/me": { body: { user_id: "user-1", username: "analyst-1", roles: ["analyst"] } },
    "/modules": { body: modulesResponse([core, rulesMod]) }, "/rules/catalog": { body: CATALOG },
    "GET /rules": { body: [] }, "/rules/workflows": { body: [] }, ...extra,
  });
}

const describedBy = (el: HTMLElement) =>
  (el.getAttribute("aria-describedby") ?? "").split(" ").map((id) => document.getElementById(id)?.textContent ?? "").join(" ");

const bodyOf = (fn: ReturnType<typeof stubApi>, key: string) => {
  const call = fn.mock.calls.filter(([u, i]) => `${i?.method ?? "GET"} ${String(u).replace(/^\/api\/v1/, "")}` === key).at(-1);
  return call ? JSON.parse(String(call[1]!.body)) : undefined;
};

describe("role-aware rule authoring (21B)", () => {
  it("offers authoring to analysts only; an approver reviews without drafting", async () => {
    stub({ "/auth/me": { body: { user_id: "user-c", username: "approver-1", roles: ["approver"] } } });
    renderAt("/rules");
    await screen.findByRole("heading", { level: 1, name: "Rules" });
    expect(screen.queryByRole("link", { name: "New rule" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Draft with model" })).toBeNull();
  });

  it("shows the authoring actions to an analyst", async () => {
    stub();
    renderAt("/rules");
    expect(await screen.findByRole("link", { name: "New rule" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Draft with model" })).toBeTruthy();
  });
});

describe("rule model", () => {
  it("converts typed text into definition JSON and back", () => {
    const d = fromDefinition(DEF);
    expect(toDefinition(d, CATALOG)).toEqual(DEF);
    const edited = { ...d, condition: { type: "any" as const, of: [
      { type: "fact" as const, kind: "deviation" as const, min_count: "2", where: [{ field: "source", op: "in" as const, value: "src-1, src-2" }] },
      { type: "not" as const, of: { type: "fact" as const, kind: "candidate" as const, min_count: "1", where: [{ field: "isolated", op: "eq" as const, value: "true" }] } },
    ] } };
    expect(toDefinition(edited, CATALOG).condition).toEqual({ type: "any", of: [
      { type: "fact", kind: "deviation", min_count: 2, where: [{ field: "source", op: "in", value: ["src-1", "src-2"] }] },
      { type: "not", of: { type: "fact", kind: "candidate", min_count: 1, where: [{ field: "isolated", op: "eq", value: true }] } },
    ] });
    expect(jsonPath(edited.condition, [1, 0])).toBe("condition.of.1.of");
    // a number that does not parse is sent as typed, so the server reports it at its path
    const bad = updateAt(d.condition, [], () => ({ ...emptyFact(), where: [{ field: "robust_z", op: "gte", value: "high" }] }));
    expect(toDefinition({ ...d, condition: bad }, CATALOG).condition).toMatchObject({ where: [{ value: "high" }] });
  });

  it("keeps only the fields of each step type in workflow JSON", () => {
    const step = { ...newStep("enrich_summary", "s-2", ["s-1"]), rule_id: "rul-1" };
    expect(toWorkflowDefinition({ name: "wf-1", description: "", scope_id: "scope-1", steps: [step] }).steps).toEqual([
      { id: "s-2", type: "enrich_summary", after: ["s-1"], subjects: "matched" }]);
    expect(emptyRule().cooldown_days).toBe(""); // no default the analyst did not choose
  });
});

describe("rules page", () => {
  it("is gated by the rules module", async () => {
    stubApi({ "/modules": { body: modulesResponse([core, mod("rules", { status: "disabled", ui_routes: ["/rules"] })]) } });
    renderAt("/rules");
    expect(await screen.findByText(/not available|disabled/i)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Rules", level: 1 })).toBeNull();
  });

  it("builds a valid definition from the visual editor and saves it", async () => {
    const fn = stub({ "POST /rules/validate": { body: OK }, "POST /rules": { status: 201, body: revision() },
                      "/rules/rul-1": { body: [revision()] }, "/investigations": { body: [] } });
    renderAt("/rules/new");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Name"), "rule-1");
    await user.type(screen.getByLabelText(/Cooldown/), "1");
    await user.click(screen.getByRole("button", { name: "Add test" }));
    await user.selectOptions(screen.getByLabelText("Test 1: attribute"), "robust_z");
    await user.selectOptions(screen.getByLabelText("Operator"), "abs_gte");
    await user.type(screen.getByLabelText(/^Value/), "4");
    await user.click(screen.getByRole("button", { name: "Add condition" }));
    await user.selectOptions(screen.getAllByLabelText("Fact kind")[1]!, "candidate");
    await user.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rules")).toBeDefined());
    const expected = {
      name: "rule-1", description: "", severity_hint: "medium", dedup_by: ["subject", "day"], cooldown_days: 1, judgment: null,
      techniques: [], condition: { type: "all", of: [
        { type: "fact", kind: "deviation", min_count: 1, where: [{ field: "robust_z", op: "abs_gte", value: 4 }] },
        { type: "fact", kind: "candidate", min_count: 1, where: [] }] },
    };
    expect(bodyOf(fn, "POST /rules/validate")).toEqual({ definition: expected });
    expect(bodyOf(fn, "POST /rules")).toEqual(expected);
  });

  it("shows server issues at their paths and does not save", async () => {
    const issues = [
      { path: "condition.of.0.where.0.value", code: "missing_source", message: "source src-9 is not configured" },
      { path: "condition.of.0.kind", code: "module_unavailable", message: "command facts need commands.parse" },
    ];
    const fn = stub({ "POST /rules/validate": { body: { valid: false, issues, content_hash: null } } });
    renderAt("/rules/new");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Name"), "rule-1");
    await user.click(screen.getByRole("button", { name: "Add test" }));
    await user.click(screen.getByRole("button", { name: "Save draft" }));
    const value = await screen.findByLabelText(/^Value/);
    await waitFor(() => expect(value.getAttribute("aria-invalid")).toBe("true"));
    expect(describedBy(value)).toBe("source src-9 is not configured");
    expect(describedBy(screen.getByLabelText("Fact kind"))).toBe("command facts need commands.parse");
    const summary = screen.getByRole("alert");
    expect(within(summary).getByText(/2 issues/)).toBeTruthy();
    expect(within(summary).getByText(/item 1 › test 1 › value/)).toBeTruthy();
    expect(bodyOf(fn, "POST /rules")).toBeUndefined();
  });

  it("opens a natural-language suggestion as a testable draft", async () => {
    const suggestion = revision({ origin: "model_proposal" });
    const fn = stub({
      "POST /rules/proposals": { body: { state: "complete", reason: null, revision: suggestion, issues: [] } },
      "/rules/rul-1": { body: [suggestion] }, "/investigations": { body: [] },
    });
    renderAt("/rules");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Describe a rule"), "request-1");
    await user.click(screen.getByRole("button", { name: "Draft with model" }));
    expect(await screen.findByText(/Model suggestion: a testable draft/)).toBeTruthy();
    expect(bodyOf(fn, "POST /rules/proposals")).toEqual({ request: "request-1" });
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("rule-1");
    expect((screen.getByRole("button", { name: "Validate" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.getByRole("heading", { name: "Replay on completed runs" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Propose/ })).toBeNull();
    // adopting the suggestion unchanged is allowed: it becomes the analyst's own revision
    expect((screen.getByRole("button", { name: "Save as my revision" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("shows replay metrics with a table alternative and labelled analyst time", async () => {
    const metrics: RevisionMetrics = {
      rule_id: "rul-1", revision: 1, revision_hash: `sha256:${"a".repeat(64)}`, replay_id: "rpl-1", historical_matches: 3,
      would_alert: 2, duplicates: 0, cooled: 1,
      days: [{ day: "2026-01-04", examined: true, matches: 1, would_alert: 1, duplicates: 0, cooled: 0 },
             { day: "2026-01-05", examined: true, matches: 2, would_alert: 1, duplicates: 0, cooled: 1 }],
      forecast: { state: "available", examined_days: 4, min_days: 4, mean_per_day: 0.5, median_per_day: 0.5, p95_per_day: 1, max_per_day: 1 },
      analyst_time: { basis: "configured", minutes_per_alert: 12, reviewed_alerts: null, historical_minutes: 24, expected_minutes_per_day: 6, reason: "no_reviewed_alerts" },
    };
    const run = { job_id: "job-1", state: "complete", created_at: "2026-01-01T00:00:00Z", plan: { purpose: "purpose-1" } };
    const fn = stub({
      "/rules/rul-1": { body: [revision()] }, "/investigations": { body: [run] },
      "POST /rules/rul-1/revisions/1/replay": { status: 201, body: { replay_id: "rpl-1", result: { jobs: [{ job_id: "job-1", state: "evaluated", reason: null, missing_kinds: [], examined_days: 4, matches: 3 }], judgment: "none" } } },
      "/rules/rul-1/revisions/1/replays/rpl-1/metrics": { body: metrics },
    });
    renderAt("/rules/rul-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("checkbox", { name: /purpose-1/ }));
    const run_ = screen.getByRole("button", { name: "Run replay" });
    expect((run_ as HTMLButtonElement).disabled).toBe(true); // no forecast minimum chosen yet: there is no default
    await user.type(screen.getByLabelText("Minimum examined days for a forecast"), "4");
    await user.click(run_);
    expect(await screen.findByText("Historical matches")).toBeTruthy();
    expect(bodyOf(fn, "POST /rules/rul-1/revisions/1/replay")).toEqual({ job_ids: ["job-1"], min_forecast_days: 4 });
    const stats = screen.getByText("Would-be alerts").closest("div")!;
    expect(within(stats).getByText("2")).toBeTruthy();
    expect(screen.getByText(/over 4 examined days/)).toBeTruthy();
    expect(screen.getByText(/Configured: site minutes per alert/)).toBeTruthy();
    expect(screen.getByText(/24 minutes for the replayed history/)).toBeTruthy();
    expect(screen.getByRole("img", { name: /Matches per day: 2026-01-04 1 matches, 2026-01-05 2 matches/ })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Table" }));
    const table = screen.getByRole("table", { name: "Matches per day" });
    expect(within(table).getByRole("row", { name: /2026-01-05 2/ })).toBeTruthy();
  });

  it("reports unknown analyst time when nothing is measured or configured", async () => {
    const { MetricsView } = await import("../pages/rules/Rules");
    const { render } = await import("@testing-library/react");
    render(<MetricsView jobs={[{ job_id: "job-2", state: "inputs_unavailable", reason: "fact_kind_unavailable", missing_kinds: ["command"] }]} metrics={{
      rule_id: "rul-1", revision: 1, revision_hash: "sha256:c", replay_id: "rpl-1", historical_matches: 0, would_alert: 0, duplicates: 0, cooled: 0,
      days: [], forecast: { state: "insufficient_coverage", examined_days: 0, min_days: 4, mean_per_day: null, median_per_day: null, p95_per_day: null, max_per_day: null },
      analyst_time: { basis: "unknown", minutes_per_alert: null, reviewed_alerts: null, historical_minutes: null, expected_minutes_per_day: null, reason: "no_reviewed_alerts_and_minutes_unset" },
    }} />);
    expect(screen.getByText("Unknown")).toBeTruthy();
    expect(screen.getByText(/analyst time is unknown/)).toBeTruthy();
    expect(screen.getByText(/Not forecast: 0 examined days, fewer than the 4/)).toBeTruthy();
    expect(screen.getByText(/missing command/)).toBeTruthy();
  });
});

describe("workflow editor", () => {
  it("shows a cycle reported by the server on the connection that closes it", async () => {
    const issues = [{ path: "steps.1.after.1", code: "cycle", message: "cycle: step-2 -> step-3 -> step-2" }];
    const fn = stub({
      "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
      "/cases/case-1/scopes": { body: [{ scope_id: "scope-1", case_id: "case-1", subject_ids: ["subj-a"], source_ids: ["src-1"],
        interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-10T00:00:00Z" }, purpose: "p", requested_by: "u", requested_at: "2026-01-01T00:00:00Z",
        valid_until: "2027-01-01T00:00:00Z", approved_by: "a", approved_at: "2026-01-01T00:00:00Z", status: "approved" }] },
      "POST /rules/workflows/validate": { body: { valid: false, issues, content_hash: null } },
    });
    renderAt("/rules/workflows/new");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Name"), "wf-1");
    await user.selectOptions(screen.getByLabelText("Case"), "case-1");
    await user.selectOptions(await screen.findByLabelText("Scope"), "scope-1");
    await user.selectOptions(screen.getByLabelText("Step type to add"), "enrich_summary");
    await user.click(screen.getByRole("button", { name: "Add step" }));
    await user.click(screen.getByRole("button", { name: "Add step" }));
    // step-2 also runs after step-3: a loop
    const step2 = screen.getByRole("group", { name: /Step 2/ });
    await user.click(within(step2).getByRole("checkbox", { name: "step-3" }));
    await user.click(screen.getByRole("button", { name: "Save draft" }));
    const alert = await screen.findByText(/Cycle: step-2 -> step-3 -> step-2/);
    expect(alert.getAttribute("role")).toBe("alert");
    const closing = document.querySelector(".wf-edges li[data-invalid]");
    expect(closing?.textContent).toMatch(/^step-3 →\s*then step-2/);
    const sent = bodyOf(fn, "POST /rules/workflows/validate").definition;
    expect(sent.scope_id).toBe("scope-1");
    expect(sent.steps).toEqual([
      { id: "match", type: "rule_match", after: [] },
      { id: "step-2", type: "enrich_summary", after: ["match", "step-3"], subjects: "matched" },
      { id: "step-3", type: "enrich_summary", after: ["step-2"], subjects: "matched" },
    ]);
    expect(bodyOf(fn, "POST /rules/workflows")).toBeUndefined();
  });
});

describe("limited rollout panel (15C)", () => {
  const overview = {
    production_enabled: false, global_ceiling: null, created_today: 0,
    global_control: { paused: false, reason: null, changed_by: null, changed_at: null },
    rules: [{
      rule_id: "rul-1", name: "rule-1", scope: { case_ids: ["case-1"], subject_refs: [], max_alerts_per_day: 3 },
      created_today: 0, suppressed_today: { production_disabled: 2, cooled: 1 }, suppressed_total: 3,
      activation: { activation_id: "act-1", rule_id: "rul-1", revision: 2, approval_id: 1, daily_ceiling: 3,
                    state: "paused", pause_reason: "rule_ceiling_exceeded", paused_at: "2026-01-01T00:00:00Z",
                    paused_by: null, pauses: 1, activated_by: "user-2", activated_at: "2026-01-01T00:00:00Z",
                    rolled_back_from: null, ended_at: null, ended_by: null, end_reason: null },
    }],
    warnings: [{ warning_id: 7, code: "rule_ceiling_exceeded", rule_id: "rul-1", revision: 2, activation_id: "act-1",
                 detail: { created: 3, daily_ceiling: 3 }, created_at: "2026-01-01T00:00:00Z", acknowledged_at: null,
                 acknowledged_by: null }],
  };

  it("shows production state, suppressed counts and warnings, and sends pause controls", async () => {
    const fn = stub({ "/auth/me": { body: APPROVER }, "/rollout": { body: overview }, "POST /rollout/rules/rul-1/resume": { body: overview.rules[0]!.activation },
                      "POST /rollout/pause": { body: overview.global_control },
                      "POST /rollout/warnings/7/acknowledge": { status: 204, body: null } });
    renderAt("/rules");
    const panel = (await screen.findByRole("heading", { name: "Limited rollout" })).closest("section")!;
    expect(within(panel).getByText(/not set \(no rule alert is created\)/)).toBeTruthy();
    expect(within(panel).getByText("off")).toBeTruthy();
    expect(within(panel).getByText("production off 2, cooldown 1")).toBeTruthy();
    expect(within(panel).getByText("Paused automatically")).toBeTruthy();
    expect(within(panel).getByText("rule_ceiling_exceeded")).toBeTruthy();
    await userEvent.click(within(panel).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(fn.mock.calls.some(([u, i]) => String(u).endsWith("/rollout/rules/rul-1/resume") && i?.method === "POST")).toBe(true));
    await userEvent.type(within(panel).getByLabelText(/Reason to pause all/), "reason-1");
    await userEvent.click(within(panel).getByRole("button", { name: "Pause all" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rollout/pause")).toEqual({ reason: "reason-1" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Acknowledge" }));
    await waitFor(() => expect(fn.mock.calls.some(([u]) => String(u).endsWith("/rollout/warnings/7/acknowledge"))).toBe(true));
  });

  it("hides resume controls from users who cannot resume, but keeps pause", async () => {
    const paused = { ...overview, global_control: { ...overview.global_control, paused: true, reason: "reason-2" } };
    stub({ "/auth/me": { body: { user_id: "user-1", username: "analyst-1", roles: ["analyst"], permissions: ["rules.pause", "rules.read"] } },
           "/rollout": { body: paused } });
    renderAt("/rules");
    const panel = (await screen.findByRole("heading", { name: "Limited rollout" })).closest("section")!;
    expect(within(panel).getByText("Paused automatically")).toBeTruthy();
    expect(within(panel).queryByRole("button", { name: "Resume" })).toBeNull();
    expect(within(panel).queryByRole("button", { name: "Resume all" })).toBeNull();
    expect(within(panel).getAllByText(/An approver resumes/).length).toBe(2);
  });

  it("stays quiet when rollout status is not available to the user", async () => {
    stub({ "/rollout": { status: 403, body: { code: "forbidden", message: "permission required" } } });
    renderAt("/rules");
    expect(await screen.findByText(/Rollout status is not available here/)).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
