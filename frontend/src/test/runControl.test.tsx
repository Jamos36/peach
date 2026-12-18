// 05C: guided and quick-start modes, per-subject progress with unknown totals, pause pending -> paused, resume and
// budget revision validation. Structural, API-shaped fixtures only (see AGENTS.md "Test fixtures").
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { BudgetsView, EstimateView, RunControl, Scope, SubjectsView } from "../api/client";
import { emptyRevision, phase, validateRevision, windowsText } from "../pages/runControlModel";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });

const SCOPE: Scope = {
  scope_id: "scope-1", case_id: "case-1", subject_ids: ["subj-a"], source_ids: ["src-1"],
  interval: { start: "2026-01-01T00:00:00+00:00", end: "2026-01-04T00:00:00+00:00" }, purpose: "purpose-a",
  requested_by: "user-1", requested_at: "2026-01-01T00:00:00+00:00", valid_until: "2027-01-01T00:00:00+00:00",
  approved_by: "user-2", approved_at: "2026-01-01T00:00:00+00:00", status: "approved",
};

const ESTIMATE: EstimateView = {
  source_id: "src-1", interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" }, windows: 3,
  rows: null, transfer_bytes: null, queries: null, basis: ["basis-a"], unknown: ["rows", "transfer_bytes", "queries"],
  truncated: false, warnings: [], test: true,
};

function formStub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, srcMod]) },
    "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
    "/cases/case-1/scopes": { body: [SCOPE] },
    "/investigations/sources": { body: [{ id: "src-1", kind: "file_export", name: "source-1", module_available: true }] },
    ...extra,
  });
}

describe("new investigation modes", () => {
  it("defaults to the quick-start form", async () => {
    formStub();
    renderAt("/investigations/new");
    expect(await screen.findByRole("heading", { name: "Scope and selection" })).toBeTruthy();
    expect((screen.getByLabelText(/Quick start/) as HTMLInputElement).checked).toBe(true);
  });

  it("guides step by step, checks each step and launches once from the last step", async () => {
    const launches: unknown[] = [];
    formStub({
      "POST /investigations/estimate": { body: ESTIMATE },
      "POST /investigations/launch": (init) => {
        launches.push(JSON.parse(String(init?.body)));
        return { status: 201, body: { job_id: "job-1" } };
      },
      "/investigations/job-1": { status: 404, body: { code: "not_found", message: "not found" } },
    });
    renderAt("/investigations/new");
    const user = userEvent.setup();
    await user.click(await screen.findByLabelText(/Guided/));
    expect(localStorage.getItem("argus.newInvestigation.mode")).toBe("guided");
    expect(screen.getByRole("heading", { name: "Step 1 of 7: Subjects" })).toBeTruthy();
    expect(screen.queryByLabelText("Approved scope")).toBeNull(); // one step at a time

    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("Choose a case.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: /Step 1 of 7/ })).toBeTruthy(); // blocked by its own fields

    await user.selectOptions(await screen.findByLabelText("Case"), "case-1");
    await user.type(screen.getByLabelText("Subject ID"), "subj-a");
    await user.click(screen.getByRole("button", { name: "Next" }));
    const scope = await screen.findByLabelText("Approved scope");
    expect(screen.getByText(/A scope is the approval for this review/)).toBeTruthy();
    await within(scope).findByRole("option", { name: /purpose-a/ });
    await user.selectOptions(scope, "scope-1");
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect((screen.getByLabelText("Source") as HTMLSelectElement).value).toBe("src-1");
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText(/3 UTC days/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("State the reason for this review.")).toBeTruthy();
    await user.type(screen.getByLabelText("Reason"), "reason-a");
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByRole("heading", { name: "Step 5 of 7: Budgets and depth" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByRole("button", { name: "Next" })).toHaveProperty("disabled", true); // estimate first
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    const panel = await screen.findByRole("region", { name: /Estimate/ });
    expect(panel.textContent).not.toMatch(/%/);
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByRole("heading", { name: "Step 7 of 7: Launch" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Launch test run" }));
    expect(launches).toHaveLength(1);
    expect(launches[0]).toMatchObject({ subject_id: "subj-a", source_id: "src-1", scope_id: "scope-1", reason: "reason-a" });
  });
});

// Run page --------------------------------------------------------------------------------------------------

const RUN = {
  job_id: "job-1", run_id: "run-1", plan_hash: "h", state: "running", attempt: 1, created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z", reason: null, case_id: "case-1", kind: "investigation.planned",
  error_code: null, cancel_requested: false, windows_committed: 1, windows_total: null,
  plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a", "subj-b"],
          interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, source_ids: ["src-1"],
          modules: ["core"], analysis_mode: "survey", budgets: { max_rows: 10 }, test: true, config_hash: "h" },
};

function control(over: Partial<RunControl> = {}): RunControl {
  return { job_id: "job-1", state: "running", pause_requested: false, cancel_requested: false, error_code: null, reason: null,
           windows_committed: 1, windows_total: null, can_pause: true, can_resume: false, ...over };
}

const SUBJECTS: SubjectsView = {
  job_id: "job-1", state: "running", expired: false, windows_committed: 1, windows_total: null,
  windows_without_subject_detail: 0,
  subjects: [
    { subject_ref: "subj-a", state: "in_progress", windows_committed: 1, windows_total: null, windows_examined: 1,
      windows_incomplete: 0, windows_not_committed: null, events: 4 },
    { subject_ref: "subj-b", state: "in_progress", windows_committed: 1, windows_total: null, windows_examined: 0,
      windows_incomplete: 1, windows_not_committed: null, events: 0 },
  ],
};

const BUDGETS: BudgetsView = {
  job_id: "job-1", state: "partial", original: { max_rows: 10 }, current: { max_rows: 10 }, revision: 0, plan_hash: "h",
  rows_spent: 10, sources: [{ source_id: "src-1", queries: 7, transfer_bytes: null }], revisions: [], can_revise: true,
  applies: "next_start",
};

function runStub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, srcMod]) },
    "/investigations/job-1": { body: RUN },
    "/investigations/job-1/progress": { body: { job_id: "job-1", state: "running", test: true, windows_committed: 1,
                                                windows_total: null, usage: {}, error_code: null, cancel_requested: false, reason: null } },
    "/investigations/job-1/coverage": { body: { job_id: "job-1", state: "available", windows: [] } },
    ...extra,
  });
}

describe("run control", () => {
  it("shows per-subject progress with unknown totals and no percentages, and lists a subject's gaps", async () => {
    runStub({
      "/investigations/job-1/control": { body: control() },
      "/investigations/job-1/subjects": { body: SUBJECTS },
      "/investigations/job-1/subjects/days?subject_ref=subj-b": { body: { job_id: "job-1", subject_ref: "subj-b", state: "running", windows: [
        { source_id: "src-1", start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z", state: "unknown", events: null, reason: "no_source_coverage" },
        { source_id: "src-1", start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z", state: "not_committed", events: null, reason: null },
      ] } },
    });
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Subjects" }));
    const table = await screen.findByRole("table", { name: "Progress by subject" });
    const [, a, b] = within(table).getAllByRole("row");
    expect(within(a!).getByText("1 of unknown")).toBeTruthy();
    expect(within(b!).getByText("1 of unknown")).toBeTruthy();
    expect(table.textContent).not.toMatch(/%/);
    expect(screen.queryByRole("progressbar")).toBeNull();
    await user.click(within(b!).getByRole("button", { name: /Gaps by day/ }));
    const gaps = await screen.findByRole("table", { name: "Windows not examined for subj-b" });
    expect(within(gaps).getByText("Unknown")).toBeTruthy();
    expect(within(gaps).getByText("Pending")).toBeTruthy(); // not a gap while the run continues
    expect(windowsText(3, 5)).toBe("3 of 5");
  });

  it("keeps a pause pending until the worker acknowledges it, then offers resume", async () => {
    let current = control();
    const calls: string[] = [];
    runStub({
      "/investigations/job-1/control": () => ({ body: current }),
      "POST /investigations/job-1/pause": () => {
        calls.push("pause");
        current = control({ pause_requested: true });
        return { status: 202, body: current };
      },
      "POST /investigations/job-1/resume": () => {
        calls.push("resume");
        current = control({ state: "queued", can_pause: true });
        return { body: current };
      },
    });
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Pause" }));
    expect(await screen.findByText(/Waiting for the worker/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull(); // still running: not paused yet

    current = control({ state: "paused", pause_requested: true, error_code: "analyst_paused", can_pause: false, can_resume: true });
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("button", { name: "Resume" })).toBeTruthy();
    expect(screen.queryByText(/Waiting for the worker/)).toBeNull();
    expect(screen.getByText(/Paused \(by an analyst\)/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Resume" }));
    expect(calls).toEqual(["pause", "resume"]);
    expect(await screen.findByRole("button", { name: "Pause" })).toBeTruthy();
    expect(phase({ state: "paused", pause_requested: true, cancel_requested: false })).toBe("idle");
  });

  it("validates a budget revision against current limits and measured spend before sending it", async () => {
    const sent: unknown[] = [];
    runStub({
      "/investigations/job-1": { body: { ...RUN, state: "partial" } },
      "/investigations/job-1/control": { body: control({ state: "partial", can_pause: false, can_resume: true }) },
      "/investigations/job-1/budgets": { body: BUDGETS },
      "PATCH /investigations/job-1/budgets": (init) => {
        sent.push(JSON.parse(String(init?.body)));
        return { body: { ...BUDGETS, current: { max_rows: 20 }, revision: 1 } };
      },
    });
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Budgets" }));
    const spent = await screen.findByRole("table", { name: "Spent per source" });
    expect(within(spent).getByText("7")).toBeTruthy();
    expect(within(spent).getByText("unknown")).toBeTruthy(); // transfer not counted: unknown, never zero

    await user.type(screen.getByLabelText("New max rows"), "5");
    await user.click(screen.getByRole("button", { name: "Record revision" }));
    expect(screen.getByText(/can only be raised \(current 10\)/)).toBeTruthy();
    expect(screen.getByText("State why the budget changes.")).toBeTruthy();
    await user.type(screen.getByLabelText("New max queries per source"), "3");
    await user.click(screen.getByRole("button", { name: "Record revision" }));
    expect(screen.getByText(/Already spent 7/)).toBeTruthy();
    expect(sent).toHaveLength(0);

    await user.clear(screen.getByLabelText("New max rows"));
    await user.type(screen.getByLabelText("New max rows"), "20");
    await user.clear(screen.getByLabelText("New max queries per source"));
    await user.type(screen.getByLabelText("Reason for the revision"), "reason-b");
    await user.click(screen.getByRole("button", { name: "Record revision" }));
    expect(await screen.findByText(/Revision 1 recorded/)).toBeTruthy();
    expect(sent).toEqual([{ budgets: { max_rows: 20 }, reason: "reason-b", expected_revision: 0 }]);
  });

  it("refuses an empty revision and sets a new limit where none was", () => {
    const view = { ...BUDGETS, current: { max_rows: 10 } };
    expect(validateRevision(view, { ...emptyRevision(), max_rows: "10" }, "r").errors.form)
      .toMatch(/No limit differs/);
    const ok = validateRevision(view, { ...emptyRevision(), max_transfer_bytes_per_source: "500" }, "r");
    expect(ok.body).toEqual({ budgets: { max_transfer_bytes_per_source: 500 }, reason: "r", expected_revision: 0 });
    expect(validateRevision(view, { ...emptyRevision(), max_rows: "1.5" }, "r").errors.max_rows)
      .toMatch(/whole number/);
  });

  it("revises the inference budgets against the ledger's spend", () => {
    const view = { ...BUDGETS, current: { max_tokens: 100 }, tokens_spent: 100, model_requests_spent: 4 };
    expect(validateRevision(view, { ...emptyRevision(), max_model_requests: "3" }, "r").errors.max_model_requests)
      .toMatch(/Already spent 4/);
    expect(validateRevision(view, { ...emptyRevision(), max_tokens: "90" }, "r").errors.max_tokens).toMatch(/only be raised/);
    expect(validateRevision(view, { ...emptyRevision(), max_tokens: "500", max_model_requests: "9" }, "r").body)
      .toEqual({ budgets: { max_tokens: 500, max_model_requests: 9 }, reason: "r", expected_revision: 0 });
  });
});
