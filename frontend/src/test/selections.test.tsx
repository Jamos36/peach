// 05B: multi-subject selection requests, the recorded summary (counts, exclusions, seed, shortage) and the
// record -> scope -> launch flow. Structural, API-shaped fixtures only (see AGENTS.md "Test fixtures").
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Scope, Selection } from "../api/client";
import { SelectionSummary } from "../pages/Selections";
import { buildSelection, emptySelection } from "../pages/selectionForm";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });

const SEL: Selection = {
  selection_id: "sel-1", case_id: "case-1", method: "random_sample", origin: "analyst", status: "draft",
  raw_count: 6, unique_count: 6, duplicates_removed: 0, subject_ids: ["subj-a", "subj-b"],
  exclusions: [
    { reason: "unknown_tenure", count: 2, subject_ids: ["subj-d"], rows: [] },
    { reason: "ineligible", count: 1, subject_ids: [], rows: [] },
  ],
  seed: 11, as_of: "2026-01-01", filters: { group: ["g-1"] }, sample_size: 5, eligible_count: 2, shortage: 3,
  roster: { id: "roster-1", version: "1", authority: "authority-1", rows: 6 }, csv_column: null,
  restrict_scope_id: null, template_id: null, template_method: null, source_case_id: null, source_scope_ids: null,
  external: null, scope_id: null, job_id: null, created_by: "user-1", created_at: "2026-01-01T00:00:00Z",
};

const SCOPE: Scope = {
  scope_id: "scope-1", case_id: "case-1", subject_ids: ["subj-a", "subj-b"], source_ids: ["src-1"],
  interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, purpose: "purpose-a",
  requested_by: "user-1", requested_at: "2026-01-01T00:00:00Z", valid_until: "2027-01-01T00:00:00Z",
  approved_by: "user-2", approved_at: "2026-01-01T00:00:00Z", status: "approved",
};

describe("selection requests", () => {
  it("builds each method's request and refuses incomplete input", () => {
    const v = emptySelection();
    expect(buildSelection(v)).toMatch(/Paste at least one/);
    expect(buildSelection({ ...v, text: "subj-a subj-b", scopeId: "scope-1" }))
      .toEqual({ method: "pasted", text: "subj-a subj-b", scope_id: "scope-1" });
    expect(buildSelection({ ...v, mode: "csv", text: "a\n", csvColumn: " sid " }))
      .toEqual({ method: "csv", text: "a\n", csv_column: "sid" });
    const random = { ...v, mode: "random_sample" as const, rosterId: "roster-1", asOf: "2026-01-01", sampleSize: "5" };
    expect(buildSelection({ ...random, sampleSize: "0" })).toMatch(/sample size/);
    expect(buildSelection({ ...random, seed: "x" })).toMatch(/seed/);
    expect(buildSelection({ ...random, seed: "7", filters: { group: " g-1, g-2 ", other: " " } })).toEqual({
      method: "random_sample", roster_id: "roster-1", as_of: "2026-01-01", sample_size: 5, seed: 7,
      filters: { group: ["g-1", "g-2"] } });
    expect(buildSelection({ ...v, mode: "template", templateId: "tpl-1" }, true)).toMatch(/as-of/);
    expect(buildSelection({ ...v, mode: "existing_case", sourceCaseId: "case-2" }))
      .toEqual({ method: "existing_case", source_case_id: "case-2" });
  });
});

describe("selection summary", () => {
  it("shows exact counts, the seed, exclusions with reasons and an underfilled sample", () => {
    render(<SelectionSummary selection={SEL} />);
    expect(screen.getByText("Seed").nextElementSibling?.textContent).toBe("11");
    expect(screen.getByText(/Underfilled: 3 fewer than requested/)).toBeTruthy();
    const list = screen.getByRole("list", { name: "Exclusions" });
    expect(within(list).getByText("Unknown tenure: 2")).toBeTruthy();
    expect(within(list).getByText(/and 1 more/)).toBeTruthy();
    expect(within(list).getByText("Does not match the eligibility filters: 1")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/%/);
  });
});

describe("multi-subject flow", () => {
  it("records a pasted selection, then launches once its scope is approved", async () => {
    const launches: { key: string | null; body: unknown }[] = [];
    const estimates: unknown[] = [];
    let created: unknown = null;
    const scoped = { ...SEL, method: "pasted" as const, seed: null, shortage: null, sample_size: null,
                     eligible_count: null, roster: null, filters: null, as_of: null, exclusions: [],
                     scope_id: "scope-1", status: "scope_requested" as const };
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
      "/cases/case-1/scopes": { body: [SCOPE] },
      "/selection-rosters": { body: [] },
      "/selection-templates": { body: [] },
      "/investigations/sources": { body: [{ id: "src-1", kind: "file_export", name: "source-1", module_available: true }] },
      "POST /cases/case-1/selections": (init) => {
        created = JSON.parse(String(init?.body));
        return { status: 201, body: scoped };
      },
      "POST /selections/sel-1/estimate": (init) => {
        estimates.push(JSON.parse(String(init?.body)));
        return { body: { selection_id: "sel-1", interval: SCOPE.interval, windows: 2, sources: [
          { source_id: "src-1", windows: 2, rows: null, transfer_bytes: 1024, queries: null, basis: ["basis-1"], unknown: ["rows", "queries"], truncated: false, warnings: [] }] } };
      },
      "POST /selections/sel-1/launch": (init) => {
        launches.push({ key: new Headers(init?.headers).get("Idempotency-Key"), body: JSON.parse(String(init?.body)) });
        return { status: 201, body: { job_id: "job-1" } };
      },
      "/investigations/job-1": { status: 404, body: { code: "not_found", message: "not found" } },
    });
    renderAt("/investigations/new");
    const user = userEvent.setup();
    await user.click(await screen.findByLabelText(/Several subjects/));
    await user.selectOptions(await screen.findByLabelText("Case"), "case-1");
    await user.type(await screen.findByLabelText("Subject IDs"), "subj-a subj-b subj-a");
    await user.click(screen.getByRole("button", { name: "Record selection" }));
    expect(created).toEqual({ method: "pasted", text: "subj-a subj-b subj-a" });
    expect(await screen.findByText("Selected subjects")).toBeTruthy();
    await user.type(await screen.findByLabelText("Reason"), "reason-a");
    await user.selectOptions(screen.getByLabelText("Analysis depth"), "exhaustive");
    expect(screen.queryByRole("button", { name: "Launch test run" })).toBeNull(); // estimate first (21B)
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    const panel = await screen.findByRole("region", { name: /Estimate: src-1/ });
    expect(within(panel).getAllByText("Unknown")).toHaveLength(2);
    expect(estimates).toEqual([{ scope_id: "scope-1", source_ids: ["src-1"], interval: SCOPE.interval, budgets: {} }]);
    await user.click(screen.getByRole("button", { name: "Launch test run" }));
    expect(launches).toHaveLength(1);
    expect(launches[0]!.body).toMatchObject({ analysis_mode: "exhaustive" });
    expect(launches[0]!.key).toMatch(/^[0-9a-f]{32}$/);
    expect(launches[0]!.body).toMatchObject({ source_ids: ["src-1"], reason: "reason-a", test: true });
  });

  it("lists selections with external drafts marked", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/selections": { body: [{ ...SEL, origin: "external", method: "external_alert",
                                external: { integration_id: "ext-1", alert_id: "alert-1", time_hint: null } }] },
    });
    renderAt("/selections");
    const table = await screen.findByRole("table");
    expect(within(table).getByText("External alert")).toBeTruthy();
    expect(within(table).getByText("External")).toBeTruthy();
  });
});
