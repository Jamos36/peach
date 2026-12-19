// 21B: approver actions on rules and workflows (15B shadow approval, 15C limited rollout approval, activation,
// deactivation and rollback, workflow approval). Controls are shown to approvers only and never to the author;
// the server keeps enforcing and its refusals are shown with their codes. Structural, API-shaped fixtures only.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Catalog, Revision, RuleDefinition, WorkflowRevision } from "../api/rules";
import type { Activation } from "../api/rollout";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const rulesMod = mod("rules", { ui_routes: ["/rules"] });
const CATALOG: Catalog = {
  kinds: [{ kind: "deviation", capability: "analytics.baseline", available: true, fields: { robust_z: "num" } }],
  operators: { num: ["abs_gte"], str: ["eq"], bool: ["eq"], list: ["contains"] }, judgment_available: false,
  step_types: [{ type: "rule_match", capability: "rules.versioned", available: true }],
  sources: [{ source_id: "src-1", name: "source-1" }], analyst_minutes_configured: false,
};
const DEF: RuleDefinition = {
  name: "rule-1", description: "", dedup_by: ["subject"], cooldown_days: 1, severity_hint: "low", judgment: null,
  techniques: [], condition: { type: "fact", kind: "deviation", min_count: 1, where: [{ field: "robust_z", op: "abs_gte", value: 4 }] },
};
const hash = (c: string) => `sha256:${c.repeat(64)}`;
const rev = (n: number, over: Partial<Revision> = {}): Revision => ({
  rule_id: "rul-1", revision: n, content_hash: hash(String(n)), definition: DEF, origin: "analyst", state: "draft",
  author: "user-1", created_at: "2026-01-01T00:00:00Z", proposed_at: null, approvals: [], ...over,
});
const APPROVER = { user_id: "user-9", username: "approver-1", roles: ["approver"],
  permissions: ["rules.approve", "rules.pause", "rules.read", "rules.rollout"] };
const ANALYST = { user_id: "user-1", username: "analyst-1", roles: ["analyst"],
  permissions: ["rules.pause", "rules.read", "rules.write"] };
const live = (n: number, level: "shadow" | "limited_rollout") => ({
  approval_id: n * 10 + (level === "shadow" ? 1 : 2), rule_id: "rul-1", revision: n, revision_hash: hash(String(n)), level,
  approver: "user-9", approved_at: "2026-01-01T00:00:00Z", revoked_at: null, revoked_reason: null,
});
const rolloutReady = (n: number) => rev(n, { state: "approved_for_shadow", approvals: [live(n, "shadow"), live(n, "limited_rollout")] });
const act = (n: number, over: Partial<Activation> = {}): Activation => ({
  activation_id: `act-${n}`, rule_id: "rul-1", revision: n, approval_id: n, daily_ceiling: 3, state: "active",
  pause_reason: null, paused_at: null, paused_by: null, pauses: 0, activated_by: "user-9", activated_at: "2026-01-01T00:00:00Z",
  rolled_back_from: null, ended_at: null, ended_by: null, end_reason: null, ...over,
});

function stub(me: object, revisions: Revision[], extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/auth/me": { body: me }, "/modules": { body: modulesResponse([core, rulesMod]) }, "/rules/catalog": { body: CATALOG },
    "GET /rules/rul-1": { body: revisions }, "/investigations": { body: [] },
    "/rollout/rules/rul-1": { body: { rule_id: "rul-1", activations: [], days: [], warnings: [] } }, ...extra,
  });
}
const bodyOf = (fn: ReturnType<typeof stubApi>, key: string) => {
  const call = fn.mock.calls.filter(([u, i]) => `${i?.method ?? "GET"} ${String(u).replace(/^\/api\/v1/, "")}` === key).at(-1);
  return call ? JSON.parse(String(call[1]!.body)) : undefined;
};
const section = async () => (await screen.findByRole("heading", { name: "Approver actions" })).closest("section")!;

describe("rule approver actions", () => {
  it("approves a proposed revision for shadow with its reviewed hash", async () => {
    const fn = stub(APPROVER, [rev(1, { state: "superseded" }), rev(2, { state: "proposed" })],
                    { "POST /rules/rul-1/revisions/2/approve": { body: rev(2, { state: "approved_for_shadow" }) } });
    renderAt("/rules/rul-1");
    const s = await section();
    await userEvent.click(within(s).getByRole("button", { name: "Approve revision 2 for shadow" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rules/rul-1/revisions/2/approve")).toEqual({ level: "shadow", revision_hash: hash("2") }));
  });

  it("keeps the approval confirmation after the revisions reload (browser e2e finding)", async () => {
    let approved = false;
    stub(APPROVER, [], {
      "GET /rules/rul-1": () => ({ body: [rev(1, approved ? { state: "approved_for_shadow", approvals: [live(1, "shadow")] } : { state: "proposed" })] }),
      "POST /rules/rul-1/revisions/1/approve": () => { approved = true; return { body: rev(1, { state: "approved_for_shadow" }) }; },
    });
    renderAt("/rules/rul-1");
    await userEvent.click(within(await section()).getByRole("button", { name: "Approve revision 1 for shadow" }));
    await screen.findByRole("heading", { name: "Limited rollout of revision 1" }); // reloaded: the shadow form is gone
    expect(screen.getByText("Revision 1 approved for shadow evaluation.")).toBeTruthy();
  });

  it("names revision authors and approvers instead of account ids (browser e2e finding)", async () => {
    stub(APPROVER, [rev(1, { state: "approved_for_shadow", approvals: [live(1, "shadow")] })],
         { "/users/names?id=user-1&id=user-9": { body: { names: { "user-1": "analyst-1", "user-9": "approver-1" } } } });
    renderAt("/rules/rul-1");
    const history = within(await screen.findByRole("region", { name: "Revision history" }));
    expect(await history.findByText("analyst-1")).toBeTruthy();
    expect(history.getByText(/Shadow by approver-1/)).toBeTruthy();
    expect(history.queryByText(/user-9/)).toBeNull();
  });

  it("shows the server's refusal code", async () => {
    stub(APPROVER, [rev(2, { state: "proposed" })], {
      "POST /rules/rul-1/revisions/2/approve": { status: 403, body: { code: "self_approval", message: "the author cannot approve" } } });
    renderAt("/rules/rul-1");
    await userEvent.click(within(await section()).getByRole("button", { name: "Approve revision 2 for shadow" }));
    expect(await screen.findByText("self_approval")).toBeTruthy();
  });

  it("offers nothing to the author or to users without approver permissions", async () => {
    stub({ ...APPROVER, user_id: "user-1" }, [rev(2, { state: "proposed" })]);
    renderAt("/rules/rul-1");
    expect(await screen.findByText(/You authored revision 2/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /for shadow/ })).toBeNull();
  });

  it("hides the approver section from analysts", async () => {
    stub(ANALYST, [rev(2, { state: "proposed" })]);
    renderAt("/rules/rul-1");
    await screen.findByRole("heading", { name: "Revision history" });
    expect(screen.queryByRole("heading", { name: "Approver actions" })).toBeNull();
  });

  it("approves a shadow-approved revision for limited rollout with the required evidence", async () => {
    const forecast = { state: "available", examined_days: 4, min_days: 4, mean_per_day: 0.5, median_per_day: 0.5, p95_per_day: 1, max_per_day: 2 };
    const summary = { created_at: "2026-01-02T00:00:00Z", expires_at: null, requested_by: "analyst-1", revision_hash: hash("2"),
                      current: true, runs: 1, examined_days: 4, matches: 3, would_alert: 2, forecast };
    const fn = stub(APPROVER, [rev(2, { state: "approved_for_shadow" })], {
      "POST /rules/rul-1/revisions/2/rollout-approval": { status: 201, body: {} },
      // browser e2e finding: the approver picks a replay from the list instead of typing an id it cannot see
      "/rules/rul-1/revisions/2/replays": { body: [
        { ...summary, replay_id: "rpl-2", forecast: { ...forecast, state: "insufficient_coverage", max_per_day: null } },
        { ...summary, replay_id: "rpl-1" }] },
    });
    renderAt("/rules/rul-1");
    const form = within(await section()).getByRole("form", { name: "Approve revision 2 for limited rollout" });
    const submit = within(form).getByRole("button", { name: "Approve for limited rollout" }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    expect((within(form).getByLabelText("Reviewed hash") as HTMLInputElement).value).toBe(hash("2"));
    const picks = within(within(form).getByRole("group", { name: "Replay evidence" }));
    expect((await picks.findByRole("radio", { name: /no forecast/ }) as HTMLInputElement).disabled).toBe(true);
    const good = picks.getByRole("radio", { name: /busiest day 2/ });
    expect(good.closest("label")!.textContent).toMatch(/analyst-1.*1 run, 4 examined days, 3 matches, 2 would-be alerts/);
    await userEvent.click(good);
    await userEvent.type(within(form).getByLabelText(/Case ids/), "case-1, case-2");
    await userEvent.type(within(form).getByLabelText(/Maximum alerts per day/), "4");
    await userEvent.type(within(form).getByLabelText(/Evaluation reference/), "ivr-1");
    await userEvent.click(submit);
    await waitFor(() => expect(bodyOf(fn, "POST /rules/rul-1/revisions/2/rollout-approval")).toEqual({
      revision_hash: hash("2"), replay_id: "rpl-1",
      scope: { case_ids: ["case-1", "case-2"], subject_refs: [], max_alerts_per_day: 4 }, evaluation_ref: "ivr-1",
    }));
  });

  it("activates, deactivates and rolls back", async () => {
    const fn = stub(APPROVER, [rev(1, { state: "superseded" }), rolloutReady(2), rolloutReady(3)], {
      "/rollout/rules/rul-1": { body: { rule_id: "rul-1", activations: [act(1, { state: "deactivated", ended_at: "2026-01-02T00:00:00Z" }), act(2)], days: [], warnings: [] } },
      "POST /rollout/rules/rul-1/activate": { status: 201, body: act(3) },
      "POST /rollout/rules/rul-1/deactivate": { body: act(2, { state: "deactivated" }) },
      "POST /rollout/rules/rul-1/rollback": { status: 201, body: act(1) },
    });
    renderAt("/rules/rul-1");
    const s = await section();
    expect(await within(s).findByText(/Revision 2 is active/)).toBeTruthy();
    expect(within(s).queryByRole("form", { name: /for limited rollout/ })).toBeNull(); // already approved for rollout
    await userEvent.type(within(s).getByLabelText(/Daily ceiling/), "2");
    await userEvent.click(within(s).getByRole("button", { name: "Activate revision 3" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rollout/rules/rul-1/activate")).toEqual({ revision: 3, daily_ceiling: 2 }));
    await userEvent.click(within(s).getByRole("button", { name: "Roll back to revision 1" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rollout/rules/rul-1/rollback")).toEqual({ revision: 1 }));
    await userEvent.type(within(s).getByLabelText(/Reason to deactivate/), "reason-1");
    await userEvent.click(within(s).getByRole("button", { name: "Deactivate" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rollout/rules/rul-1/deactivate")).toEqual({ reason: "reason-1" }));
  });
});

describe("workflow approval", () => {
  const wfRev = (over: Partial<WorkflowRevision> = {}): WorkflowRevision => ({
    workflow_id: "wf-1", revision: 1, content_hash: hash("w"), state: "proposed", author: "user-1",
    created_at: "2026-01-01T00:00:00Z", proposed_at: "2026-01-01T00:00:00Z", approvals: [],
    definition: { name: "workflow-1", description: "", scope_id: "scope-1", steps: [{ id: "s1", type: "rule_match", after: [], rule_id: "rul-1", revision: 1 }] },
    ...over,
  } as WorkflowRevision);

  it("lets an approver who is not the author approve a proposed workflow revision", async () => {
    const fn = stubApi({
      "/auth/me": { body: APPROVER }, "/modules": { body: modulesResponse([core, rulesMod]) }, "/rules/catalog": { body: CATALOG },
      "GET /rules": { body: [] }, "/rules/workflows/wf-1": { body: [wfRev()] }, "/cases": { body: [] },
      "POST /rules/workflows/wf-1/revisions/1/approve": { body: wfRev({ state: "approved" }) },
    });
    renderAt("/rules/workflows/wf-1");
    await userEvent.click(await screen.findByRole("button", { name: "Approve revision 1" }));
    await waitFor(() => expect(bodyOf(fn, "POST /rules/workflows/wf-1/revisions/1/approve")).toEqual({ revision_hash: hash("w") }));
  });

  it("does not offer approval to the author", async () => {
    stubApi({
      "/auth/me": { body: { ...APPROVER, user_id: "user-1" } }, "/modules": { body: modulesResponse([core, rulesMod]) },
      "/rules/catalog": { body: CATALOG }, "GET /rules": { body: [] }, "/rules/workflows/wf-1": { body: [wfRev()] }, "/cases": { body: [] },
    });
    renderAt("/rules/workflows/wf-1");
    await screen.findByRole("heading", { name: "Revision history" });
    expect(screen.queryByRole("button", { name: "Approve revision 1" })).toBeNull();
  });
});
