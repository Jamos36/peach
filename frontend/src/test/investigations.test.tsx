// 05A: New Investigation form validation, estimate unknowns, idempotent launch and the event explorer links.
// Structural, API-shaped fixtures only (see AGENTS.md "Test fixtures").
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import type { EstimateView, EventPage, Scope } from "../api/client";
import { EventsTable } from "../pages/Investigation";
import { emptyForm, toDraft, utcInterval, validate, type FormValues } from "../pages/investigationForm";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });

const SCOPE: Scope = {
  scope_id: "scope-1", case_id: "case-1", subject_ids: ["subj-a"], source_ids: ["src-1"],
  interval: { start: "2026-01-01T00:00:00+00:00", end: "2026-01-04T00:00:00+00:00" }, purpose: "purpose-a",
  requested_by: "user-1", requested_at: "2026-01-01T00:00:00+00:00", valid_until: "2027-01-01T00:00:00+00:00",
  approved_by: "user-2", approved_at: "2026-01-01T00:00:00+00:00", status: "approved",
};

function values(over: Partial<FormValues> = {}): FormValues {
  return { ...emptyForm(), caseId: "case-1", scopeId: "scope-1", subjectId: "subj-a", sourceId: "src-1",
           reason: "reason-a", from: "2026-01-01", to: "2026-01-03", ...over };
}

describe("form validation", () => {
  it("accepts a selection inside the scope and builds a UTC half-open interval", () => {
    expect(validate(values(), SCOPE)).toEqual({});
    expect(toDraft(values({ budgets: { ...emptyForm().budgets, max_rows: "10" } }))).toEqual({
      case_id: "case-1", scope_id: "scope-1", subject_id: "subj-a", source_id: "src-1", reason: "reason-a",
      interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" }, budgets: { max_rows: 10 }, test: true,
    });
  });

  it("requires every field and rejects reversed or invalid days", () => {
    const e = validate(emptyForm(), undefined);
    expect(Object.keys(e).sort()).toEqual(["caseId", "from", "reason", "scopeId", "sourceId", "subjectId", "to"]);
    expect(validate(values({ from: "2026-01-03", to: "2026-01-01" }), SCOPE).to).toMatch(/before the first day/);
    expect(validate(values({ from: "2026-02-30" }), SCOPE).from).toBeTruthy();
    expect(utcInterval("2026-01-02", "2026-01-01")).toBeNull();
  });

  it("refuses subjects, sources and days outside the approved scope", () => {
    const e = validate(values({ subjectId: "subj-b", sourceId: "src-2", from: "2025-12-31", to: "2026-01-04" }), SCOPE);
    expect(e.subjectId).toMatch(/not in the approved scope/);
    expect(e.sourceId).toMatch(/not in the approved scope/);
    expect(e.from).toMatch(/before the approved scope/);
    expect(e.to).toMatch(/after the approved scope/);
    expect(validate(values({ subjectId: "subj a" }), SCOPE).subjectId).toMatch(/opaque ID/);
    expect(validate(values(), { ...SCOPE, status: "expired" }).scopeId).toMatch(/expired/);
    expect(validate(values(), { ...SCOPE, status: "pending" }).scopeId).toMatch(/not approved/);
  });

  it("treats empty budgets as unset and rejects non-integers", () => {
    expect(toDraft(values()).budgets).toEqual({});
    const e = validate(values({ budgets: { ...emptyForm().budgets, max_rows: "-1", max_elapsed_seconds: "1.5" } }), SCOPE);
    expect(e.max_rows).toBeTruthy();
    expect(e.max_elapsed_seconds).toBeTruthy();
  });
});

const ESTIMATE: EstimateView = {
  source_id: "src-1", interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" }, windows: 3,
  rows: null, transfer_bytes: 2048, queries: null, basis: ["staged file size; rows are unknown until scanned"],
  unknown: ["rows", "queries"], truncated: false, warnings: [], test: true,
};

function stubForm(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, srcMod]) },
    "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
    "/cases/case-1/scopes": { body: [SCOPE] },
    "/investigations/sources": { body: [{ id: "src-1", kind: "file_export", name: "source-1", module_available: true },
                                        { id: "src-2", kind: "file_export", name: "source-2", module_available: true }] },
    ...extra,
  });
}

async function fillForm() {
  const user = userEvent.setup();
  await user.selectOptions(await screen.findByLabelText("Case"), "case-1");
  const scope = screen.getByLabelText("Approved scope");
  await within(scope).findByRole("option", { name: /purpose-a/ });
  await user.selectOptions(scope, "scope-1");
  await user.type(screen.getByLabelText("Reason"), "reason-a");
  return user;
}

describe("new investigation", () => {
  it("shows validation errors and sends nothing when the form is incomplete", async () => {
    const fetch = stubForm();
    renderAt("/investigations/new");
    await userEvent.click(await screen.findByRole("button", { name: "Estimate" }));
    expect(screen.getByText("Choose a case.")).toBeTruthy();
    expect(screen.getByText("State the reason for this review.")).toBeTruthy();
    expect(screen.getByLabelText("Reason").getAttribute("aria-invalid")).toBe("true");
    expect(fetch.mock.calls.some(([u]) => String(u).includes("/estimate"))).toBe(false);
  });

  it("prefills from the scope, shows the UTC range and estimate unknowns, then launches with one key", async () => {
    const launches: { key: string | null; body: unknown }[] = [];
    stubForm({
      "POST /investigations/estimate": { body: ESTIMATE },
      "POST /investigations/launch": (init) => {
        launches.push({ key: new Headers(init?.headers).get("Idempotency-Key"), body: JSON.parse(String(init?.body)) });
        return { status: 201, body: { job_id: "job-1" } };
      },
      "/investigations/job-1": { status: 404, body: { code: "not_found", message: "not found" } },
    });
    renderAt("/investigations/new");
    const user = await fillForm();
    expect((screen.getByLabelText("Subject ID") as HTMLInputElement).value).toBe("subj-a");
    expect((screen.getByLabelText("Source") as HTMLSelectElement).value).toBe("src-1");
    expect(within(screen.getByLabelText("Source")).getByRole("option", { name: /source-2.*not in scope/ })).toHaveProperty("disabled", true);
    expect(screen.getByText(/Queried interval/).textContent).toBe(
      "Queried interval: 2026-01-01 00:00 UTC up to 2026-01-04 00:00 UTC (exclusive), 3 UTC days.");
    expect((screen.getByLabelText("Test run: no alerts, notifications, publication or production cases") as HTMLInputElement).checked).toBe(true);

    expect(screen.queryByRole("button", { name: /Launch/ })).toBeNull(); // launch only after an estimate
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    const panel = await screen.findByRole("region", { name: /Estimate/ });
    expect(within(panel).getAllByText("Unknown")).toHaveLength(2);
    expect(within(panel).getByText(/2,048 bytes|2048 bytes|2\.048 bytes/)).toBeTruthy();
    expect(within(panel).getByText(/Not measured by this source: rows, queries/)).toBeTruthy();
    expect(panel.textContent).not.toMatch(/%/);

    await user.click(within(panel).getByRole("button", { name: "Launch test run" }));
    expect(launches).toHaveLength(1);
    expect(launches[0]!.key).toMatch(/^[0-9a-f]{32}$/);
    expect(launches[0]!.body).toMatchObject({ subject_id: "subj-a", source_id: "src-1", scope_id: "scope-1", test: true,
                                              interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" } });
    expect(launches[0]!.body).not.toHaveProperty("analysis_mode"); // default: the single-source run
  });

  it("sends model budgets and a chosen analysis depth only when set (21B)", async () => {
    const sent: Record<string, unknown>[] = [];
    stubForm({
      "POST /investigations/estimate": (init) => { sent.push(JSON.parse(String(init?.body))); return { body: ESTIMATE }; },
      "POST /investigations/launch": (init) => { sent.push(JSON.parse(String(init?.body))); return { status: 201, body: { job_id: "job-1" } }; },
      "/investigations/job-1": { status: 404, body: { code: "not_found", message: "not found" } },
    });
    renderAt("/investigations/new");
    const user = await fillForm();
    await user.type(screen.getByLabelText("Max model tokens"), "500");
    await user.type(screen.getByLabelText("Max model requests"), "7");
    const depth = screen.getByLabelText("Analysis depth") as HTMLSelectElement;
    expect(depth.value).toBe("");
    await user.selectOptions(depth, "deep");
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    await user.click(await screen.findByRole("button", { name: "Launch test run" }));
    expect(sent).toHaveLength(2);
    for (const body of sent) expect(body).toMatchObject({ budgets: { max_tokens: 500, max_model_requests: 7 }, analysis_mode: "deep" });
  });

  it("offers to create a case even when cases already exist (21B)", async () => {
    let created: unknown = null;
    stubForm({
      "POST /cases": (init) => { created = JSON.parse(String(init?.body)); return { status: 201, body: { case_id: "case-2", title: "case-title-2", owner_id: "user-1", created_at: "2026-01-02T00:00:00Z" } }; },
      "/cases/case-2/scopes": { body: [] },
    });
    renderAt("/investigations/new");
    const user = userEvent.setup();
    await within(await screen.findByLabelText("Case")).findByRole("option", { name: "case-title-1" });
    await user.click(screen.getByText("Create a new case"));
    await user.type(screen.getByLabelText("New case title"), "case-title-2");
    await user.click(screen.getByRole("button", { name: "Create case" }));
    expect(created).toEqual({ title: "case-title-2" });
  });

  it("requires a new estimate after the selection changes", async () => {
    stubForm({ "POST /investigations/estimate": { body: ESTIMATE } });
    renderAt("/investigations/new");
    const user = await fillForm();
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    await screen.findByRole("button", { name: "Launch test run" });
    await user.click(screen.getByLabelText("Test run: no alerts, notifications, publication or production cases"));
    expect(screen.queryByRole("button", { name: /Launch/ })).toBeNull();
    expect(screen.getByText(/selection changed since the last estimate/)).toBeTruthy();
  });

  it("keeps the scope request confirmation visible while the case's scopes reload (browser e2e finding)", async () => {
    let requested: unknown = null;
    const inner = stubForm({
      "/cases/case-1/scopes": { body: [] },
      "POST /cases/case-1/scopes": (init) => { requested = JSON.parse(String(init?.body)); return { status: 201, body: { ...SCOPE, status: "pending" } }; },
    });
    let lists = 0; // the reload after the request answers with network latency, as in a browser
    vi.stubGlobal("fetch", async (u: RequestInfo | URL, init?: RequestInit) => {
      if (String(u).endsWith("/cases/case-1/scopes") && (init?.method ?? "GET") === "GET" && ++lists > 1) await new Promise((r) => setTimeout(r, 30));
      return inner(u, init);
    });
    renderAt("/investigations/new");
    const user = userEvent.setup();
    await within(await screen.findByLabelText("Case")).findByRole("option", { name: "case-title-1" });
    await user.selectOptions(screen.getByLabelText("Case"), "case-1");
    await user.type(await screen.findByLabelText("Subject IDs"), "subj-a subj-b");
    await user.click(screen.getByRole("checkbox", { name: /src-1/ }));
    await user.type(screen.getByLabelText("First day (UTC)", { selector: "#sr-from" }), "2026-01-01");
    await user.type(screen.getByLabelText("Last day (UTC, included)", { selector: "#sr-to" }), "2026-01-03");
    await user.type(screen.getByLabelText("Valid through (UTC day)"), "2027-01-01");
    await user.type(screen.getByLabelText("Purpose"), "purpose-a");
    await user.click(screen.getByRole("button", { name: "Request scope" }));
    expect(await screen.findByText(/Requested\. It appears as pending/)).toBeTruthy();
    expect(requested).toMatchObject({ subject_ids: ["subj-a", "subj-b"], source_ids: ["src-1"], purpose: "purpose-a" });
    await new Promise((r) => setTimeout(r, 80)); // the scopes reload has settled
    expect(screen.getByText(/Requested\. It appears as pending/)).toBeTruthy();
  });

  it("shows a scope refusal as code and message", async () => {
    stubForm({ "POST /investigations/estimate": { status: 403, body: { code: "subject_out_of_scope", message: "request is outside the approved scope", detail: { scope_check: "subject_out_of_scope" } } } });
    renderAt("/investigations/new");
    const user = await fillForm();
    await user.click(screen.getByRole("button", { name: "Estimate" }));
    expect((await screen.findByRole("alert")).textContent).toContain("subject_out_of_scope");
  });
});

const PAGE: EventPage = {
  job_id: "job-1", state: "available", reason: null, source_id: "src-1",
  interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" },
  events: [
    { timestamp: "2026-01-01T10:00:00Z", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a",
      action: "act-1", resource: "res-1", outcome: null, device_ref: null, process_name: null, mapping_version: "map-1:1",
      link: { source_id: "src-1", source_event_id: "ev-1", raw_locator: "row:1", url: "https://viewer.internal/doc/src-1?loc=row%3A1" } },
    { timestamp: "2026-01-02T10:00:00Z", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a",
      action: "act-1", resource: "res-2", outcome: null, device_ref: null, process_name: null, mapping_version: "map-1:1",
      link: { source_id: "src-1", source_event_id: null, raw_locator: "row:3", url: null } },
  ],
  next_cursor: null, truncated: false, returned: 2, matched_total: 2, withheld: 0, warnings: [],
};

describe("event explorer", () => {
  it("renders source links as plain links with the raw locator and never fetches them", () => {
    const fetch = stubApi({});
    render(<MemoryRouter><EventsTable page={PAGE} /></MemoryRouter>);
    const rows = within(screen.getByRole("table", { name: "Events" })).getAllByRole("row");
    const link = within(rows[1]!).getByRole("link", { name: "Open in source" });
    expect(link.getAttribute("href")).toBe("https://viewer.internal/doc/src-1?loc=row%3A1");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    expect(within(rows[1]!).getByText("row:1")).toBeTruthy();
    expect(within(rows[2]!).queryByRole("link")).toBeNull(); // no template: locator text only
    expect(within(rows[2]!).getByText("row:3")).toBeTruthy();
    expect(within(rows[2]!).getAllByText("unknown").length).toBeGreaterThan(0); // nulls read as unknown
    expect(fetch).not.toHaveBeenCalled();
  });

  it("shows coverage gaps and an expired event state on the run page", async () => {
    const run = { job_id: "job-1", run_id: "run-1", plan_hash: "h", state: "partial", attempt: 1, created_at: "2026-01-01T00:00:00Z",
                  updated_at: "2026-01-01T00:00:00Z", reason: null, case_id: "case-1", kind: "investigation.single_source",
                  error_code: null, cancel_requested: false, windows_committed: 1, windows_total: 2,
                  plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a"],
                          interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, source_ids: ["src-1"],
                          modules: ["core"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" } };
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/investigations/job-1": { body: run },
      "/investigations/job-1/progress": { body: { job_id: "job-1", state: "partial", test: true, windows_committed: 1, windows_total: 2,
                                                  usage: { rows: 3, source0_queries: 2, source0_transfer_bytes: 512 }, error_code: null, cancel_requested: false,
                                                  reason: "1 of 2 windows committed" } }, // the server's reason repeats the count: shown once
      "/investigations/job-1/coverage": { body: { job_id: "job-1", state: "available", windows: [
        { source_id: "src-1", start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z", state: "examined", committed_at: "2026-01-05T00:00:00Z",
          events: 3, invalid_rows: 0, source_rejected: 0, subjects_incomplete: 0, truncated: false },
        { source_id: "src-1", start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z", state: "not_committed", committed_at: null,
          events: null, invalid_rows: null, source_rejected: null, subjects_incomplete: null, truncated: null },
      ] } },
      "/investigations/job-1/events?limit=50": { body: { ...PAGE, state: "expired", reason: "scope_expired", events: [] } },
    });
    renderAt("/investigations/job-1");
    // measured progress loaded; per-source spend is named by the source, not by its plan index
    expect(await screen.findByText("(rows: 3, src-1 queries: 2, src-1 transfer bytes: 512)")).toBeTruthy();
    expect(screen.getAllByText(/1 of 2 windows committed/)).toHaveLength(1);
    expect(screen.getByRole("tab", { name: "Timeline" }).getAttribute("aria-selected")).toBe("true"); // run has data
    await userEvent.click(screen.getByRole("tab", { name: "Coverage by day" }));
    const table = await screen.findByRole("table", { name: "Coverage by UTC day" });
    const [, day1, day2] = within(table).getAllByRole("row");
    expect(within(day1!).getByText("Examined")).toBeTruthy();
    expect(within(day2!).getByText("Not committed (gap)")).toBeTruthy();
    expect(within(day2!).queryByText("0")).toBeNull();
    expect(screen.getByRole("button", { name: "Resume" })).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: "Events" }));
    expect((await screen.findByRole("status")).textContent).toMatch(/approved scope has expired/);
  });
});
