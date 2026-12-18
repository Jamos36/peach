// 21B (08B, 09C on the run page): the coverage-policy label (exhaustive only when the server says so, partial with
// its reasons in words and codes), stage accounting with unknown denominators, model review apart from machine
// processing, exploration windows, and the Reconciliation tab with run reconciliation and a two-run comparison.
// Structural, API-shaped fixtures only (see AGENTS.md "Test fixtures").
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Comparison, CoverageReport, ExplorationView, RunReconciliation } from "../api/reconciliation";
import { reasonText } from "../pages/reconciliation/model";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });
const discovery = mod("discovery", { provides: ["discovery.windows"] });

const PLAN = {
  purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a"],
  interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, source_ids: ["src-1"],
  modules: ["core"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h",
};

function run(id: string, over: Record<string, unknown> = {}) {
  return {
    job_id: id, run_id: `run-${id}`, plan_hash: "h", state: "complete", attempt: 1, created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z", reason: null, case_id: "case-1", kind: "investigation.planned", error_code: null,
    cancel_requested: false, windows_committed: 2, windows_total: 2, plan: { ...PLAN, run_id: `run-${id}` }, ...over,
  };
}

const POLICY: CoverageReport = {
  job_id: "job-1", job_state: "complete",
  policy: { requested: "survey", version: "v1", detail: "aggregate", stages: ["retrieval", "features"], exploration: null,
            sequences: null, parameters_hash: "p" },
  policy_recorded: true, label: "partial", policy_complete: false,
  reasons: ["policy_not_exhaustive:survey", "unknown_denominator:retrieval:aggregate_only", "skipped:features:gap=2"],
  sampled_stages: ["exploration_sampling"],
  stages: [
    { stage: "retrieval", kind: "machine", declared: true, unit: "event", state: "partial", eligible: null, processed: 40,
      sampled: null, sampling: null, skipped: {}, truncated: false, reason: "aggregate_only" },
    { stage: "features", kind: "machine", declared: true, unit: "subject_day", state: "partial", eligible: 4, processed: 2,
      sampled: null, sampling: null, skipped: { gap: 2 }, truncated: false, reason: null },
    { stage: "exploration_sampling", kind: "review", declared: true, unit: "subject_day", state: "sampled", eligible: 3,
      processed: 1, sampled: 1, sampling: { method: "stratified", seed: 7 }, skipped: {}, truncated: false, reason: null },
  ],
  machine: { events_eligible: null, events_processed: 0, events_counted_by_aggregate: 40, subject_days_eligible: 4,
             subject_days_processed: 2 },
  model_review: [{ label: "candidate", eligible: null, reviewed: 0, not_complete: { unavailable: 1 }, events_shown_to_model: 0 }],
};

const EXPLORATION: ExplorationView = {
  job_id: "job-1", state: "available",
  sample: { job_id: "job-1", method: "stratified", seed: 7, seed_source: "run_id",
            config: { max_windows: 2, min_events: 1, strata: [], review_max: 1, seed: null },
            eligible: 3, excluded_candidate: 1, excluded_not_examined: 0, excluded_below_min_events: 0,
            strata: [{ stratum: "all", eligible: 3, sampled: 1 }],
            windows: [{ window_id: "exp-1", label: "exploration", subject_ref: "subj-a", source_id: "src-1",
                        period: { start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z" }, stratum: "all", events: 5 }] },
  windows: [{ window: { window_id: "exp-1", label: "exploration", subject_ref: "subj-a", source_id: "src-1",
                        period: { start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z" }, stratum: "all", events: 5 },
              review: { state: "outside_review_bound", reason: null, draft: null, reviewed_at: null } }],
};

const RECON: RunReconciliation = {
  job_id: "job-1", case_id: "case-1", state: "complete", analysis_mode: "survey",
  interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, source_ids: ["src-1"], subject_ids: ["subj-a"],
  coverage_state: "available", subject_days: 2, omitted_subject_days: 1, complete_gap_subject_days: 1,
  sources: [{ source_id: "src-1", subject_days: 2, examined: 1, omitted: 1, omitted_by_cause: { budget: 1 }, events_examined: 9,
              examined_by_aggregate: 1, rows_rejected: null, invalid_rows: 0, queries_spent: 3, queries_limit: null,
              transfer_bytes_spent: null, transfer_bytes_limit: null }],
  omitted_periods: [{ source_id: null, start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z", cause: "budget", code: "max_rows",
                      causes_by_source: { "src-1": "budget" }, subject_refs: ["subj-a"] }],
  overlaps: { subject_days_multi_source: 0, by_sources: {} },
  unresolved_identities: { state: "unknown", total: null, by_reason: { ambiguous: 1 }, subjects_affected: null, sources: [
    { source_id: "src-1", resolution: "directory", state: "unknown", reason: "directory_unset", excluded_aliases: {}, subject_shortages: {}, subjects_affected: null },
  ], row_attribution: {} },
  aggregate_vs_detailed_compared: 0, aggregate_vs_detailed: [], needs_acknowledgement: true,
};

const COMPARISON: Comparison = {
  case_id: "case-1", interval: RECON.interval, source_ids: ["src-1"], subject_ids: ["subj-a"],
  a: { job_id: "job-1", state: "complete", analysis_mode: "survey", budgets: {}, windows_committed: 2 },
  b: { job_id: "job-2", state: "complete", analysis_mode: "exhaustive", budgets: {}, windows_committed: 2 },
  compared: 2, matched: 1, by_cause: { budget: 1 }, by_kind: { omitted_in_a: 1 },
  sources: [{ source_id: "src-1", compared: 2, matched: 1, differences: 1, by_cause: { budget: 1 }, events_a: 9, events_b: 9 }],
  differences: [{ source_id: "src-1", subject_ref: "subj-a", start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z",
                  kind: "omitted_in_a", cause: "budget", delta: null, a: { state: "not_committed", cause: "budget" },
                  b: { state: "examined", events: 4, examined_by: "detailed" } }],
  differences_total: 3, truncated: true, omitted_periods_a: [], omitted_periods_b: [],
  unresolved_identities: RECON.unresolved_identities,
};

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, srcMod, discovery]) },
    "/investigations/job-1": { body: run("job-1") },
    "/investigations": { body: [run("job-1"), run("job-2"), run("job-3", { case_id: "case-2" })] },
    "/investigations/job-1/progress": { body: { job_id: "job-1", state: "complete", test: true, windows_committed: 2,
                                                windows_total: 2, usage: {}, error_code: null, cancel_requested: false, reason: null } },
    "/investigations/job-1/control": { body: { job_id: "job-1", state: "complete", pause_requested: false, cancel_requested: false,
                                               error_code: null, reason: null, windows_committed: 2, windows_total: 2, can_pause: false, can_resume: false } },
    "/investigations/job-1/coverage": { body: { job_id: "job-1", state: "available", windows: [] } },
    "/investigations/job-1/timeline": { body: { job_id: "job-1", state: "expired" } },
    "/investigations/job-1/coverage-policy": { body: POLICY },
    "/investigations/job-1/exploration": { body: EXPLORATION },
    "/investigations/job-1/reconciliation": { body: RECON },
    ...extra,
  });
}

describe("reason text", () => {
  it("puts each partial reason in words", () => {
    expect(reasonText("policy_not_exhaustive:deep")).toBe("The requested policy is deep, not exhaustive.");
    expect(reasonText("job_state:partial")).toBe("The run ended partial, not complete.");
    expect(reasonText("unknown_denominator:retrieval:aggregate_only")).toBe("Retrieval: the number of eligible units is unknown (aggregate_only).");
    expect(reasonText("skipped:features:gap=2")).toBe("Features skipped 2 units: gap.");
    expect(reasonText("incomplete:baseline:3/5")).toBe("Baseline processed 3 of 5 units.");
    expect(reasonText("sampled:exploration_sampling")).toBe("Exploration sampling was sampled, not processed in full.");
    expect(reasonText("stage_not_declared:normalization")).toBe("Normalization is not declared by the policy.");
    expect(reasonText("something_new")).toBe("something_new");
  });
});

describe("coverage policy on the run page", () => {
  it("labels a partial run with its reasons and keeps unknown denominators unknown", async () => {
    stub();
    renderAt("/investigations/job-1");
    expect(await screen.findByText("Coverage label")).toBeTruthy();
    const facts = screen.getByText("Coverage label").nextElementSibling as HTMLElement;
    expect(within(facts).getByText("Partial")).toBeTruthy();
    expect(within(facts).getByText(/policy survey/)).toBeTruthy();
    expect(screen.queryByText("Exhaustive")).toBeNull();

    // the full report lives in Coverage by day
    await userEvent.setup().click(screen.getByRole("tab", { name: "Coverage by day" }));
    const panel = await screen.findByRole("region", { name: "Coverage policy" });
    expect(within(panel).getByText("The requested policy is survey, not exhaustive.")).toBeTruthy();
    expect(within(panel).getByText("policy_not_exhaustive:survey")).toBeTruthy();
    const stages = within(panel).getByRole("table", { name: "Stage accounting" });
    const retrieval = within(stages).getByRole("row", { name: /Retrieval/ });
    expect(within(retrieval).getAllByText("unknown").length).toBeGreaterThan(0);
    expect(within(stages).getByText(/stratified, seed 7/)).toBeTruthy();
    expect(within(stages).getByText("gap 2")).toBeTruthy();
    const review = within(panel).getByRole("table", { name: "Model review (counted apart from machine processing)" });
    expect(within(review).getByText("unavailable 1")).toBeTruthy();
    expect(within(panel).getByText(/never normalized/)).toBeTruthy();
  });

  it("says Exhaustive only when the server labels the run exhaustive", async () => {
    stub({ "/investigations/job-1/coverage-policy": { body: { ...POLICY, label: "exhaustive", reasons: [], policy_complete: true } } });
    renderAt("/investigations/job-1");
    const facts = (await screen.findByText("Coverage label")).nextElementSibling as HTMLElement;
    expect(within(facts).getByText("Exhaustive")).toBeTruthy();
  });

  it("states in words when the discovery module is off", async () => {
    stub({ "/investigations/job-1/coverage-policy": { status: 424, body: { code: "module_unavailable", message: "x" } },
           "/investigations/job-1/exploration": { status: 424, body: { code: "module_unavailable", message: "x" } } });
    renderAt("/investigations/job-1");
    await userEvent.setup().click(await screen.findByRole("tab", { name: "Coverage by day" }));
    await waitFor(() => expect(screen.getAllByText(/discovery module is not available on this server/)).toHaveLength(2));
    expect(screen.queryByText("Coverage label")).toBeNull();
  });

  it("lists exploration windows with their sampling denominators and review state", async () => {
    stub();
    renderAt("/investigations/job-1");
    await userEvent.setup().click(await screen.findByRole("tab", { name: "Coverage by day" }));
    const panel = await screen.findByRole("region", { name: "Exploration outside ranked periods" });
    expect(await within(panel).findByText(/1 of 3 eligible ordinary subject-days sampled/)).toBeTruthy();
    expect(within(panel).getByText(/seed 7/)).toBeTruthy();
    const table = within(panel).getByRole("table", { name: "Exploration windows" });
    expect(within(table).getByText("Outside review bound")).toBeTruthy();
  });
});

describe("reconciliation tab", () => {
  it("shows omissions by cause, complete gaps, unknown identities and spend against limits", async () => {
    stub();
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Reconciliation" }));
    expect(await screen.findByText(/1 of 2 subject-days omitted/)).toBeTruthy();
    const sources = screen.getByRole("table", { name: "Reconciliation by source" });
    expect(within(sources).getByText("Budget reached 1")).toBeTruthy();
    expect(within(sources).getByText("not reported")).toBeTruthy(); // rows rejected unknown
    expect(within(sources).getByText(/3 of not set/)).toBeTruthy();
    const periods = screen.getByRole("table", { name: "Omitted periods" });
    expect(within(periods).getByText("All sources (complete gap)")).toBeTruthy();
    expect(within(periods).getByText("max_rows")).toBeTruthy();
    expect(screen.getByText(/Unresolved identities: unknown/)).toBeTruthy();
    expect(screen.getByText(/report sign-off asks you to acknowledge/)).toBeTruthy();
  });

  it("states expired coverage in words", async () => {
    stub({ "/investigations/job-1/reconciliation": { body: { ...RECON, coverage_state: "expired", omitted_subject_days: null,
                                                             complete_gap_subject_days: null, sources: [], omitted_periods: [] } } });
    renderAt("/investigations/job-1");
    await userEvent.setup().click(await screen.findByRole("tab", { name: "Reconciliation" }));
    expect(await screen.findByText(/coverage records have expired; omitted periods are unknown/)).toBeTruthy();
  });

  it("compares with another run of the same case and shows a bounded difference list", async () => {
    const fn = stub({ "/reconciliation/compare?a=job-1&b=job-2&limit=500": { body: COMPARISON } });
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Reconciliation" }));
    const picker = await screen.findByLabelText("Run to compare");
    const options = within(picker).getAllByRole("option").map((o) => (o as HTMLOptionElement).value);
    expect(options).toEqual(["", "job-2"]); // same case only, never this run
    await user.selectOptions(picker, "job-2");
    await user.click(screen.getByRole("button", { name: "Compare" }));
    const diffs = await screen.findByRole("table", { name: "Differences" });
    expect(within(diffs).getByText("Omitted in this run")).toBeTruthy();
    expect(screen.getByText(/Showing the first 1 of 3 differences/)).toBeTruthy();
    expect(fn.mock.calls.some(([u]) => String(u).endsWith("/reconciliation/compare?a=job-1&b=job-2&limit=500"))).toBe(true);
  });

  it("explains a scope mismatch with the differing fields", async () => {
    stub({ "/reconciliation/compare?a=job-1&b=job-2&limit=500": { status: 409, body: {
      code: "scope_mismatch", message: "x", detail: { differences: [
        { field: "subject_ids", only_in_a: 1, only_in_b: 2 }, { field: "source_ids", a: ["src-1"], b: ["src-2"] }] } } } });
    renderAt("/investigations/job-1");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Reconciliation" }));
    await user.selectOptions(await screen.findByLabelText("Run to compare"), "job-2");
    await user.click(screen.getByRole("button", { name: "Compare" }));
    await waitFor(() => expect(screen.getByText(/approved scope differs/)).toBeTruthy());
    expect(screen.getByText(/Subjects differ: 1 only in this run, 2 only in the other run/)).toBeTruthy();
    expect(screen.getByText(/Sources differ: src-1 here, src-2 in the other run/)).toBeTruthy();
  });
});
