// 10B: multi-resolution explorer. Level of detail per zoom span without loading the full history (API calls only
// for the visible window and level), gap vs zero at every level, synced cursor across tracks, drill-down
// breadcrumbs, layer separation, annotations CRUD, date comparison and multi-subject tabs limited to the run.
// Structural, API-shaped fixtures only (see AGENTS.md).
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import {
  axisLabel, axisTicks, binsOf, breadcrumbs, combine, coveredShare, DAY, HOUR, levelFor, liveCells, MINUTE, SECOND, summaryCell, type Cell,
} from "../pages/timeline/lod";
import { MemoryRouter } from "react-router";
import { App } from "../App";
import { linkToken, setLinkToken } from "../workspace/linked";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const J = "/investigations/job-1";
const IV = { start: "2021-01-01T00:00:00Z", end: "2026-01-01T00:00:00Z" };
const T = (s: string) => Date.parse(s);

// --- pure model ---------------------------------------------------------------------------------------------

describe("level of detail model", () => {
  it("picks years, months, days, hours, minutes and seconds by visible span", () => {
    expect(levelFor(5 * 365 * DAY)).toBe("year");
    expect(levelFor(365 * DAY)).toBe("month");
    expect(levelFor(31 * DAY)).toBe("day");
    expect(levelFor(DAY)).toBe("hour");
    expect(levelFor(2 * HOUR)).toBe("minute");
    expect(levelFor(5 * MINUTE)).toBe("second");
    expect(levelFor(10 * SECOND)).toBe("second");
  });

  it("bins by UTC calendar months", () => {
    const bins = binsOf({ start: T("2025-01-15T00:00:00Z"), end: T("2025-03-02T00:00:00Z") }, "month");
    expect(bins.map((b) => new Date(b.start).toISOString().slice(0, 10))).toEqual(["2025-01-15", "2025-02-01", "2025-03-01"]);
  });

  it("keeps a gap, a measured zero and an unknown count apart when combining", () => {
    const cell = (day: number, state: Cell["state"], events: number | null): Cell =>
      ({ source: "src-1", start: day * DAY, end: (day + 1) * DAY, state, events, lowerBound: false, aggregated: false, reason: null });
    const bin = { start: 0, end: 2 * DAY };
    expect(combine("src-1", bin, [cell(0, "gap", null), cell(1, "gap", null)], 2).state).toBe("gap");
    expect(combine("src-1", bin, [cell(0, "zero", 0), cell(1, "zero", 0)], 2)).toMatchObject({ state: "zero", events: 0 });
    expect(combine("src-1", bin, [cell(0, "zero", 0), cell(1, "gap", null)], 2)).toMatchObject({ state: "partial_gap", events: null });
    expect(combine("src-1", bin, [cell(0, "counted", 3)], 2)).toMatchObject({ state: "unknown", events: null }); // a missing day is not zero
    expect(combine("src-1", bin, [cell(0, "counted", 3), cell(1, "zero", 0)], 2)).toMatchObject({ state: "counted", events: 3 });
  });

  it("classifies summary counts: not committed is a gap, never zero", () => {
    const s = (events: number | null, reason: string | null, windows: number) => ({
      summary_id: "s", level: "daily" as const, subject_ref: "subj-a", period: { start: "2025-01-01T00:00:00Z", end: "2025-01-02T00:00:00Z" },
      events, complete: true, flags: [], windows: [], unavailable: [], sources: [{ source_id: "src-1", events, reason, windows, windows_examined: windows }],
    });
    expect(summaryCell(s(0, null, 1), "src-1").state).toBe("zero");
    expect(summaryCell(s(null, "not_committed", 0), "src-1").state).toBe("gap");
    expect(summaryCell(s(null, "not_committed", 1), "src-1").state).toBe("partial_gap");
    expect(summaryCell(s(null, "window_spans_period", 1), "src-1").state).toBe("unknown");
  });

  it("marks uncovered parts of a live day as gaps and unread days as lower bounds", () => {
    const d0 = T("2025-02-12T00:00:00Z");
    const windows = [
      { source_id: "src-1", start: "2025-02-12T00:00:00Z", end: "2025-02-12T12:00:00Z", state: "examined", events: 2, reason: null, available: true, unavailable_reason: null },
    ];
    expect(coveredShare(windows, "src-1", d0 + 11 * HOUR, d0 + 13 * HOUR)).toBe(0.5);
    const bins = [9, 10, 13].map((h) => ({ start: d0 + h * HOUR, end: d0 + (h + 1) * HOUR }));
    const ev = { timestamp: "2025-02-12T09:10:00Z" } as never;
    const done = liveCells(bins, [{ source: "src-1", day: "2025-02-12", windows, dayState: "examined", events: [ev], complete: true, skipped: false }]);
    expect(done.map((c) => [c.state, c.events])).toEqual([["counted", 1], ["zero", 0], ["gap", null]]);
    const partial = liveCells(bins, [{ source: "src-1", day: "2025-02-12", windows, dayState: "examined", events: [ev], complete: false, skipped: false }]);
    expect(partial.map((c) => [c.state, c.lowerBound])).toEqual([["counted", true], ["unknown", false], ["gap", false]]);
  });

  it("builds breadcrumbs from the run down to the containing day and hour", () => {
    const run = { start: T(IV.start), end: T(IV.end) };
    const crumbs = breadcrumbs({ start: T("2025-02-12T09:00:00Z"), end: T("2025-02-12T10:00:00Z") }, run);
    expect(crumbs.map((c) => c.label)).toEqual(["Whole run", "2025", "2025-02", "2025-02-12", "2025-02-12 09:00"]);
  });
});

// --- explorer -----------------------------------------------------------------------------------------------

function runBody(subjects = ["subj-a", "subj-b"]) {
  return {
    job_id: "job-1", run_id: "run-1", plan_hash: "h", state: "complete", attempt: 1, created_at: IV.start, updated_at: IV.start,
    reason: null, case_id: "case-1", kind: "investigation.single_source", error_code: null, cancel_requested: false,
    windows_committed: 3, windows_total: 3,
    plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: subjects, interval: IV,
            source_ids: ["src-1"], modules: ["core", "analytics"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" },
  };
}
const tday = (d: string, state: string, events: number | null) => ({
  source_id: "src-1", day: d, state, events, examined_by: state === "examined" ? "detailed" : null, detailed_fallback: null,
  truncated: null, subjects_incomplete: null, invalid_rows: null, count_note: null,
});
const TIMELINE = { job_id: "job-1", state: "available", interval: IV, source_ids: ["src-1"],
                   days: [tday("2025-02-11", "not_committed", null), tday("2025-02-12", "examined", 3)] };

const pad = (n: number) => String(n).padStart(2, "0");
const sum = (level: "monthly" | "daily", start: string, end: string, events: number | null, reason: string | null = null, windows = 1, extra = {}) => ({
  summary_id: `s-${start}`, level, subject_ref: "subj-a", period: { start, end }, events, complete: events !== null, flags: [], unavailable: [],
  windows: [], sources: [{ source_id: "src-1", events, reason, windows, windows_examined: events === null ? 0 : windows }], ...extra,
});
const month = (y: number, m: number, events: number | null, reason: string | null = null, windows = 1) =>
  sum("monthly", `${y}-${pad(m)}-01T00:00:00Z`, m === 12 ? `${y + 1}-01-01T00:00:00Z` : `${y}-${pad(m + 1)}-01T00:00:00Z`, events, reason, windows);
const view = (level: string, summaries: unknown[], window = IV) => ({
  job_id: "job-1", state: "available", reason: null, level, window, window_clipped: false, total: summaries.length, offset: 0, summaries, statement: "machine summary",
});
const q = (o: Record<string, string>) => `?${new URLSearchParams(o).toString()}`;
const summariesUrl = (level: string, subject: string, from: string, to: string) => `${J}/summaries${q({ level, subject, from, to })}`;

const MONTHS_ALL = [
  ...Array.from({ length: 12 }, (_, i) => month(2022, i + 1, null, "not_committed", 0)), // 2022: no coverage
  ...Array.from({ length: 12 }, (_, i) => month(2023, i + 1, 0)), // 2023: covered, measured zero
  month(2025, 1, 5), month(2025, 2, 0), month(2025, 3, null, "not_committed", 0),
];
const DAYS_FEB = [
  sum("daily", "2025-02-10T00:00:00Z", "2025-02-11T00:00:00Z", 0),
  sum("daily", "2025-02-11T00:00:00Z", "2025-02-12T00:00:00Z", null, "not_committed", 0),
  sum("daily", "2025-02-12T00:00:00Z", "2025-02-13T00:00:00Z", 3),
];
const DAY_12 = sum("daily", "2025-02-12T00:00:00Z", "2025-02-13T00:00:00Z", 3, null, 1, { windows: [
  { source_id: "src-1", start: "2025-02-12T00:00:00Z", end: "2025-02-12T12:00:00Z", state: "examined", events: 3, reason: null, available: true, unavailable_reason: null },
  { source_id: "src-1", start: "2025-02-12T12:00:00Z", end: "2025-02-13T00:00:00Z", state: "not_committed", events: null, reason: null, available: false, unavailable_reason: "not_committed" },
] });
const ev = (ts: string, subject: string, i: number) => ({
  timestamp: ts, original_offset_minutes: 0, precision: "second", subject_ref: subject, action: `act-${i}`, resource: `res-${i}`,
  outcome: null, device_ref: null, process_name: null, mapping_version: "1",
  link: { source_id: "src-1", source_event_id: `ev-${i}`, raw_locator: `row:${i}`, url: null },
});
const EVENTS_12 = { job_id: "job-1", state: "available", reason: null, source_id: "src-1", interval: IV, next_cursor: null, truncated: false,
                    returned: 3, matched_total: null, withheld: 0, warnings: [],
                    events: [ev("2025-02-12T09:00:00Z", "subj-a", 1), ev("2025-02-12T09:30:00Z", "subj-a", 2), ev("2025-02-12T09:40:00Z", "subj-b", 3)] };
const cand = {
  candidate: { candidate_id: "cand-1", job_id: "job-1", rank: 1, subject_ref: "subj-a", period: { start: "2025-02-12T00:00:00Z", end: "2025-02-13T00:00:00Z" },
    basis: "single_source", isolated: false, magnitude: { robust_z: 4, z_signal: null, abs_signal: null },
    persistence: { deviating_days: 1, span_days: 1, longest_run_days: 1 },
    corroboration: { independent_sources: 1, lineages: ["src-1"], sources: ["src-1"], features: ["events"], change_points: 0 },
    coverage: { state: "complete", gap_days: [] }, signals: [], change_points: [] },
  review: { state: "not_requested", reason: null, draft: null, reviewed_at: null }, publishable: false, publication_block: "discovery_only",
};
const CHANGE = { source_id: "src-1", subject_ref: "subj-a", feature: "events", key: null, day: "2025-02-12", abs_change: 3, effect: 1,
                 gap_days_between: 0, support_labels: [], context: [], classification_hint: "activity_change", hint_reasons: [] };

function stubExplorer(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, mod("file_export", { provides: ["source.file_export"] })]) },
    [J]: { body: runBody() },
    [`${J}/progress`]: { body: { job_id: "job-1", state: "complete", test: true, windows_committed: 3, windows_total: 3, usage: {}, error_code: null, cancel_requested: false, reason: null } },
    [`${J}/timeline`]: { body: TIMELINE },
    [`${J}/deviations`]: { body: { job_id: "job-1", state: "available", run: { status: "stored" }, total: 0, deviations: [] } },
    [`${J}/changes`]: { body: { job_id: "job-1", state: "available", run: { status: "stored" }, total: 1, changes: [CHANGE] } },
    [`${J}/candidates`]: { body: { job_id: "job-1", state: "available", review: null, candidates: [cand] } },
    [`${J}/subjects`]: { body: { job_id: "job-1", state: "complete", expired: false, windows_committed: 3, windows_total: 3, windows_without_subject_detail: 0,
      subjects: ["subj-a", "subj-b", "subj-x"].map((s) => ({ subject_ref: s, state: "finished", windows_committed: 1, windows_total: 3, windows_examined: 1, windows_incomplete: 0, windows_not_committed: 2, events: 1 })) } },
    [`${J}/annotations?subject=subj-a`]: { body: { job_id: "job-1", total: 0, annotations: [] } },
    [`${J}/annotations?subject=subj-b`]: { body: { job_id: "job-1", total: 0, annotations: [] } },
    [summariesUrl("monthly", "subj-a", IV.start, IV.end)]: { body: view("monthly", MONTHS_ALL) },
    [summariesUrl("monthly", "subj-b", IV.start, IV.end)]: { body: view("monthly", []) },
    [summariesUrl("monthly", "subj-a", "2025-01-01T00:00:00Z", "2026-01-01T00:00:00Z")]: { body: view("monthly", MONTHS_ALL.slice(24)) },
    [summariesUrl("daily", "subj-a", "2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z")]: { body: view("daily", DAYS_FEB) },
    [summariesUrl("daily", "subj-a", "2025-02-12T00:00:00Z", "2025-02-13T00:00:00Z")]: { body: view("daily", [DAY_12]) },
    [summariesUrl("daily", "subj-a", "2025-02-11T00:00:00Z", "2025-02-12T00:00:00Z")]: { body: view("daily", [DAYS_FEB[1]]) },
    [`${J}/events?source=src-1&window=2025-02-12&limit=200`]: { body: EVENTS_12 },
    ...extra,
  });
}

const paths = (fetch: ReturnType<typeof stubApi>) => fetch.mock.calls.map(([u, init]) => `${(init as RequestInit | undefined)?.method ?? "GET"} ${String(u).replace(/^\/api\/v1/, "")}`);

async function openExplorer() {
  renderAt(J);
  return (await screen.findByRole("group", { name: /Explorer timeline/ })) as HTMLElement;
}
const cellAt = (root: HTMLElement, start: string) => root.querySelector(`[data-track="source:src-1"] [data-start="${start}"]`) as SVGGElement | null;
const resolution = () => screen.getAllByRole("status").find((e) => e.classList.contains("ex-resolution"))!;

describe("time axis labels (browser e2e finding: hour ticks overlapped)", () => {
  const T = Date.UTC(2026, 0, 1);
  it("labels sub-day ticks by time of day only; the breadcrumb carries the date", () => {
    expect(axisLabel({ start: T + 9 * HOUR, end: T + 10 * HOUR }, "hour")).toBe("09:00");
    expect(axisLabel({ start: T + 9 * HOUR + 5 * MINUTE, end: T + 9 * HOUR + 6 * MINUTE }, "minute")).toBe("09:05");
    expect(axisLabel({ start: T + 7 * SECOND, end: T + 8 * SECOND }, "second")).toBe("00:00:07");
    expect(axisLabel({ start: T, end: T + DAY }, "day")).toBe("2026-01-01");
  });

  it("keeps few enough ticks that labels never overlap within the plot width", () => {
    for (const [level, size, n] of [["hour", HOUR, 24], ["day", DAY, 31], ["minute", MINUTE, 60], ["second", SECOND, 60]] as const) {
      const bins = Array.from({ length: n }, (_, i) => ({ start: T + i * size, end: T + (i + 1) * size }));
      const ticks = axisTicks(bins, level, 840);
      expect(ticks[0]).toEqual(bins[0]);
      const slot = 840 / n * (ticks.length > 1 ? (bins.indexOf(ticks[1]!) - bins.indexOf(ticks[0]!)) : n);
      expect(slot).toBeGreaterThanOrEqual(axisLabel(bins[0]!, level).length * 6.6 + 8);
    }
  });
});

describe("explorer levels of detail", () => {
  it("zooms from years to hours by drill-down, requesting only the visible window at each level", async () => {
    const fetch = stubExplorer();
    const chart = await openExplorer();
    await waitFor(() => expect(cellAt(chart, "2022-01-01T00:00:00.000Z")).toBeTruthy());
    expect(resolution().getAttribute("data-level")).toBe("year");
    // years: gap (2022) vs measured zero (2023) vs unknown (2021: nothing reported) vs partial (2025)
    expect(cellAt(chart, "2022-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("gap");
    expect(cellAt(chart, "2022-01-01T00:00:00.000Z")!.querySelector("rect")!.getAttribute("fill")).toMatch(/^url\(#ex-subj-a-hatch\)$/);
    expect(cellAt(chart, "2023-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("zero");
    expect(cellAt(chart, "2021-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("unknown");
    expect(cellAt(chart, "2025-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("partial-gap");
    let calls = paths(fetch);
    expect(calls.filter((c) => c.includes("/summaries"))).toEqual([`GET ${summariesUrl("monthly", "subj-a", IV.start, IV.end)}`]);
    expect(calls.some((c) => c.includes("/events"))).toBe(false);

    fireEvent.click(cellAt(chart, "2025-01-01T00:00:00.000Z")!); // year -> months
    await waitFor(() => expect(resolution().getAttribute("data-level")).toBe("month"));
    await waitFor(() => expect(cellAt(chart, "2025-02-01T00:00:00.000Z")).toBeTruthy());
    expect(cellAt(chart, "2025-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("bar");
    expect(cellAt(chart, "2025-02-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("zero");
    expect(cellAt(chart, "2025-03-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("gap");
    const crumbs = screen.getByRole("navigation", { name: "Drill-down" });
    expect(within(crumbs).getByText("2025").getAttribute("aria-current")).toBe("location");

    fireEvent.click(cellAt(chart, "2025-02-01T00:00:00.000Z")!); // month -> days
    await waitFor(() => expect(cellAt(chart, "2025-02-11T00:00:00.000Z")).toBeTruthy());
    expect(resolution().getAttribute("data-level")).toBe("day");
    expect(cellAt(chart, "2025-02-10T00:00:00.000Z")!.getAttribute("data-kind")).toBe("zero");
    expect(cellAt(chart, "2025-02-11T00:00:00.000Z")!.getAttribute("data-kind")).toBe("gap");
    expect(cellAt(chart, "2025-02-12T00:00:00.000Z")!.getAttribute("data-events")).toBe("3");
    expect(within(crumbs).getAllByRole("button").map((b) => b.textContent)).toEqual(["Whole run", "2025"]);

    fireEvent.click(cellAt(chart, "2025-02-12T00:00:00.000Z")!); // day -> hours, live events for that day only
    await waitFor(() => expect(cellAt(chart, "2025-02-12T09:00:00.000Z")?.getAttribute("data-kind")).toBe("bar"));
    expect(resolution().getAttribute("data-level")).toBe("hour");
    expect(resolution().getAttribute("data-origin")).toBe("live");
    expect(cellAt(chart, "2025-02-12T09:00:00.000Z")!.getAttribute("data-events")).toBe("2"); // subj-b's event is not this subject's
    expect(cellAt(chart, "2025-02-12T10:00:00.000Z")!.getAttribute("data-kind")).toBe("zero"); // covered and fully read
    expect(cellAt(chart, "2025-02-12T13:00:00.000Z")!.getAttribute("data-kind")).toBe("gap"); // window not committed
    const table = screen.getByRole("table", { name: /Events in the visible window/ });
    expect(within(table).getAllByRole("row").length).toBe(3); // header + 2 events
    calls = paths(fetch);
    expect(calls.filter((c) => c.includes("/events"))).toEqual([`GET ${J}/events?source=src-1&window=2025-02-12&limit=200`]);
    expect(calls.filter((c) => c.includes("/summaries")).length).toBe(4); // one per level visited, never the full history of events

    await userEvent.click(within(crumbs).getByRole("button", { name: "2025" }));
    expect(resolution().getAttribute("data-level")).toBe("month");
  });

  it("does not read a day that is not covered: the live level shows a gap, not zero", async () => {
    const fetch = stubExplorer({ [summariesUrl("daily", "subj-a", "2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z")]: { body: view("daily", DAYS_FEB) } });
    const chart = await openExplorer();
    await waitFor(() => expect(cellAt(chart, "2025-01-01T00:00:00.000Z")).toBeTruthy());
    fireEvent.click(cellAt(chart, "2025-01-01T00:00:00.000Z")!);
    await waitFor(() => expect(cellAt(chart, "2025-02-01T00:00:00.000Z")).toBeTruthy());
    fireEvent.click(cellAt(chart, "2025-02-01T00:00:00.000Z")!);
    await waitFor(() => expect(cellAt(chart, "2025-02-11T00:00:00.000Z")).toBeTruthy());
    fireEvent.click(cellAt(chart, "2025-02-11T00:00:00.000Z")!);
    await waitFor(() => expect(cellAt(chart, "2025-02-11T05:00:00.000Z")?.getAttribute("data-kind")).toBe("gap"));
    expect(chart.querySelectorAll('[data-track="source:src-1"] [data-kind="zero"]').length).toBe(0);
    expect(paths(fetch).some((c) => c.includes("/events"))).toBe(false);
  });

  it("falls back to the run's daily counts when per-subject summaries are unavailable, and says so", async () => {
    stubExplorer({ [summariesUrl("monthly", "subj-a", IV.start, IV.end)]: { status: 424, body: { code: "module_unavailable", message: "m" } } });
    const chart = await openExplorer();
    expect(await screen.findByText(/Per-subject summaries are not available \(module_unavailable\)/)).toBeTruthy();
    await waitFor(() => expect(resolution().getAttribute("data-origin")).toBe("timeline"));
    expect(cellAt(chart, "2025-01-01T00:00:00.000Z")!.getAttribute("data-kind")).toBe("partial-gap"); // 2025-02-11 is a gap
  });
});

describe("explorer tracks, layers and notes", () => {
  it("syncs the cursor across every track and the linked table", async () => {
    stubExplorer();
    const chart = await openExplorer();
    await waitFor(() => expect(cellAt(chart, "2023-01-01T00:00:00.000Z")).toBeTruthy());
    const table = screen.getByRole("table", { name: /Visible periods/ });
    const row = within(table).getByText("2023").closest("tr")!;
    fireEvent.pointerEnter(row);
    const cursors = [...chart.querySelectorAll('[data-track] [data-kind="cursor"]')];
    const tracks = chart.querySelectorAll("[data-track]");
    expect(cursors.length).toBe(tracks.length);
    expect(new Set(cursors.map((c) => c.getAttribute("data-x"))).size).toBe(1);
    expect(row.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByTestId("ex-readout").textContent).toMatch(/^2023 UTC · src-1: measured zero/);
  });

  it("keeps observed facts, hypotheses and analyst notes on separate, toggleable layers", async () => {
    stubExplorer();
    const chart = await openExplorer();
    await waitFor(() => expect(chart.querySelector('[data-kind="ranked-window"]')).toBeTruthy());
    expect(chart.querySelector('[data-kind="ranked-window"]')!.closest("[data-track]")!.getAttribute("data-layer")).toBe("hypothesis");
    expect(chart.querySelector('[data-kind="change"]')!.closest("[data-track]")!.getAttribute("data-layer")).toBe("observed");
    expect(chart.querySelector('[data-track="notes"]')!.getAttribute("data-layer")).toBe("note");
    expect(chart.querySelector('[data-kind="ranked-window"] title')!.textContent).toMatch(/computed ranking, not a finding/);
    await userEvent.click(screen.getByRole("checkbox", { name: /Hypotheses/ }));
    expect(chart.querySelector('[data-track="hypotheses"]')).toBeNull();
    expect(chart.querySelector('[data-track="source:src-1"]')).toBeTruthy();
    await userEvent.click(screen.getByRole("checkbox", { name: /Observed facts/ }));
    expect(chart.querySelector('[data-layer="observed"]')).toBeNull();
    expect(chart.querySelector('[data-track="notes"]')).toBeTruthy();
    expect(screen.getByRole("list", { name: "Explorer legend" }).textContent).toMatch(/hypothesis: computed ranking or model review, not a fact/);
  });

  it("creates, edits and deletes an analyst note on the visible window", async () => {
    let notes: Record<string, unknown>[] = [];
    let posted: Record<string, unknown> | null = null;
    const note = (over = {}) => ({ annotation_id: "ann-1", job_id: "job-1", kind: "analyst_note", subject_ref: "subj-a", source_id: null,
      start: "2023-01-01T00:00:00Z", end: "2024-01-01T00:00:00Z", text: "note-1", author: "user-1", author_name: "admin-1",
      created_at: "2026-01-02T00:00:00Z", updated_at: "2026-01-02T00:00:00Z", version: 1, ...over });
    const fetch = stubExplorer({
      [`${J}/annotations?subject=subj-a`]: () => ({ body: { job_id: "job-1", total: notes.length, annotations: notes } }),
      [`POST ${J}/annotations`]: (init) => { posted = JSON.parse(String(init!.body)); notes = [note()]; return { status: 201, body: notes[0] }; },
      [`PATCH ${J}/annotations/ann-1`]: (init) => { notes = [note({ text: JSON.parse(String(init!.body)).text, version: 2 })]; return { body: notes[0] }; },
      [`DELETE ${J}/annotations/ann-1`]: () => { notes = []; return { status: 204, body: null }; },
    });
    const chart = await openExplorer();
    await waitFor(() => expect(cellAt(chart, "2023-01-01T00:00:00.000Z")).toBeTruthy());
    const panel = screen.getByRole("region", { name: "Analyst notes" });
    // 21B: the difference from case notes is stated where the notes are written
    expect(within(panel).getByText(/can be edited and deleted.*case notes are append-only/)).toBeTruthy();
    await userEvent.type(within(panel).getByLabelText("Note"), "note-1");
    await userEvent.click(within(panel).getByRole("button", { name: "Add note" }));
    await waitFor(() => expect(chart.querySelector('[data-kind="note"][data-note="ann-1"]')).toBeTruthy());
    expect(posted).toEqual({ text: "note-1", start: IV.start, end: IV.end, subject_ref: "subj-a", source_id: null });
    expect(within(panel).getByText("note-1")).toBeTruthy();

    await userEvent.click(within(panel).getByRole("button", { name: "Edit" }));
    const input = within(panel).getByLabelText("Edit note");
    await userEvent.clear(input);
    await userEvent.type(input, "note-2");
    await userEvent.click(within(panel).getByRole("button", { name: "Save" }));
    expect(await within(panel).findByText("note-2")).toBeTruthy();
    expect(JSON.parse(String(fetch.mock.calls.find(([, i]) => (i as RequestInit | undefined)?.method === "PATCH")![1]!.body))).toEqual({ text: "note-2", expected_version: 1 });

    await userEvent.click(within(panel).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(chart.querySelector('[data-kind="note"]')).toBeNull());
    // notes never touch evidence: no write other than the annotations endpoints
    expect(paths(fetch).filter((c) => !c.startsWith("GET")).every((c) => c.includes("/annotations"))).toBe(true);
  });

  it("compares two date windows around a change point from stored summaries and the series comparison", async () => {
    const before = q({ feature: "events", subject: "subj-a", source: "src-1", anchor: "2025-02-12", before: "14", after: "14" });
    const fetch = stubExplorer({
      [summariesUrl("daily", "subj-a", "2025-01-29T00:00:00Z", "2025-02-12T00:00:00Z")]: { body: view("daily", [DAYS_FEB[0], DAYS_FEB[1]]) },
      [summariesUrl("daily", "subj-a", "2025-02-12T00:00:00Z", "2025-02-26T00:00:00Z")]: { body: view("daily", [DAYS_FEB[2]]) },
      [`${J}/compare${before}`]: { body: { job_id: "job-1", state: "available", run: null, comparison: {
        source_id: "src-1", subject_ref: "subj-a", feature: "events", key: null, anchor: "2025-02-12", abs_change: 3, effect: 1, comparator: "all covered days",
        before: { period: IV, n: 1, median: 0, mad: 0, days: ["2025-02-10"], values: [0], gaps: [{ day: "2025-02-11", reason: "not_committed" }], covered_share: 0.07 },
        after: { period: IV, n: 1, median: 3, mad: 0, days: ["2025-02-12"], values: [3], gaps: [], covered_share: 0.07 } } } },
    });
    await openExplorer();
    const panel = screen.getByRole("region", { name: "Compare two date windows" });
    await userEvent.selectOptions(within(panel).getByLabelText(/Around a change point/), "0");
    expect((within(panel).getByLabelText("Window A from") as HTMLInputElement).value).toBe("2025-01-29");
    expect((within(panel).getByLabelText("Window B from") as HTMLInputElement).value).toBe("2025-02-12");
    await userEvent.click(within(panel).getByRole("button", { name: "Compare" }));
    const t = await within(panel).findByRole("table", { name: "Window comparison" });
    const cells = (label: string) => [...within(t).getByText(label).closest("tr")!.querySelectorAll("td")].map((c) => c.textContent);
    expect(cells("Days with a coverage gap")).toEqual(["1", "0"]);
    expect(cells("Events (all days measured)")).toEqual(["unknown", "unknown"]); // gap and unreported days are never zero
    expect(cells("Events on measured days")).toEqual(["0", "3"]);
    const s = within(panel).getByRole("table", { name: "Change point series comparison" });
    expect([...within(s).getByText("Median").closest("tr")!.querySelectorAll("td")].map((c) => c.textContent)).toEqual(["0", "3"]);
    expect(paths(fetch).filter((c) => c.includes("/events"))).toEqual([]);
  });
});

describe("multi-subject tabs", () => {
  it("offers one tab per run subject only, each keeping its own view, and compares two run subjects", async () => {
    let body: unknown = null;
    stubExplorer({
      [`POST ${J}/compare-subjects`]: (init) => {
        body = JSON.parse(String(init!.body));
        const roll = (s: string, events: number | null) => ({ subject_ref: s, rollup: { ...month(2025, 1, events), subject_ref: s }, periods: [{ ...month(2025, 1, events, events === null ? "not_committed" : null, events === null ? 0 : 1), subject_ref: s }] });
        return { body: { job_id: "job-1", state: "available", reason: null, window: IV, window_clipped: false, subjects: [roll("subj-a", 4), roll("subj-b", null)] } };
      },
    });
    const chart = await openExplorer();
    const tabs = screen.getByRole("tablist", { name: "Subjects" });
    expect(within(tabs).getAllByRole("tab").map((t) => t.textContent!.split(" · ")[0])).toEqual(["subj-a", "subj-b", "Compare subjects"]);
    await waitFor(() => expect(cellAt(chart, "2025-01-01T00:00:00.000Z")).toBeTruthy());
    fireEvent.click(cellAt(chart, "2025-01-01T00:00:00.000Z")!);
    await waitFor(() => expect(resolution().getAttribute("data-level")).toBe("month"));

    await userEvent.click(within(tabs).getByRole("tab", { name: /^subj-b/ }));
    const b = screen.getByRole("region", { name: "Explorer for subj-b" });
    expect(within(b).getByRole("status").getAttribute("data-level")).toBe("year");
    await userEvent.click(within(tabs).getByRole("tab", { name: /^subj-a/ }));
    expect(within(screen.getByRole("region", { name: "Explorer for subj-a" })).getByRole("status").getAttribute("data-level")).toBe("month");

    await userEvent.click(within(tabs).getByRole("tab", { name: "Compare subjects" }));
    const a = screen.getByLabelText("Subject A") as HTMLSelectElement;
    expect([...a.options].map((o) => o.value)).toEqual(["subj-a", "subj-b"]); // subj-x is not a subject of this run
    await userEvent.click(screen.getByRole("button", { name: "Compare" }));
    const t = await screen.findByRole("table", { name: "Subject comparison" });
    expect(body).toEqual({ subjects: ["subj-a", "subj-b"], level: "monthly", narrative: false });
    const row = within(t).getByText("2025-01").closest("tr")!;
    expect(row.querySelectorAll("td")[0]!.textContent).toMatch(/^4 measured/);
    expect(row.querySelectorAll("td")[1]!.querySelector("[data-state]")!.getAttribute("data-state")).toBe("gap");
  });
});

// --- 02C: chart alternative, window bookmarks, linked windows ------------------------------------------------

const WS = { layout: [], theme: "system", active_views: {}, views: [], bookmarks: [] };

class Channel {
  static all: Channel[] = [];
  posted: unknown[] = [];
  onmessage: ((ev: MessageEvent) => void) | null = null;
  constructor(readonly name: string) { Channel.all.push(this); }
  postMessage(m: unknown) { this.posted.push(structuredClone(m)); }
  close() {}
}

describe("explorer workspace features (02C)", () => {
  it("offers a table-only view with the same window and keeps the chart described", async () => {
    stubExplorer();
    const chart = await openExplorer();
    expect(chart.getAttribute("aria-describedby")).toBe("ex-subj-a-keys ex-subj-a-readout");
    expect(document.getElementById("ex-subj-a-keys")?.textContent).toMatch(/Keys:/);
    await userEvent.click(screen.getAllByRole("button", { name: "Table only" })[0]!);
    expect(chart.hidden).toBe(true);
    expect(screen.getAllByText(/Chart hidden\. The table below lists every period/).length).toBeGreaterThan(0);
    expect(screen.getAllByRole("table").length).toBeGreaterThan(0);
    await userEvent.click(screen.getAllByRole("button", { name: "Chart and table" })[0]!);
    expect(chart.hidden).toBe(false);
  });

  it("bookmarks the visible time window as ids and times", async () => {
    let body: unknown = null;
    stubExplorer({ "/workspace": { body: WS }, "POST /workspace/bookmarks": (init) => {
      body = JSON.parse(String(init!.body));
      return { status: 201, body: { bookmark_id: "bm-1", kind: "window", target_id: "job-1", label: "l", subject_ref: "subj-a", start: IV.start, end: IV.end, created_at: IV.start } };
    } });
    await openExplorer();
    const region = screen.getByRole("region", { name: "Explorer for subj-a" });
    await userEvent.click(await within(region).findByRole("button", { name: "Bookmark this time window" }));
    await waitFor(() => expect(body).toMatchObject({ kind: "window", target_id: "job-1", subject_ref: "subj-a",
                                                    start: "2021-01-01T00:00:00.000Z", end: "2026-01-01T00:00:00.000Z" }));
    expect(Object.keys(body as object).sort()).toEqual(["end", "kind", "label", "start", "subject_ref", "target_id"]);
  });

  it("opens a bookmarked window at that window", async () => {
    stubExplorer({ "/workspace": { body: WS } });
    render(<MemoryRouter initialEntries={[{ pathname: J, state: { window: { start: "2025-02-01T00:00:00Z", end: "2025-03-01T00:00:00Z", subject: "subj-a" } } }]}><App /></MemoryRouter>);
    await screen.findByRole("group", { name: /Explorer timeline/ });
    await waitFor(() => expect(resolution().getAttribute("data-level")).toBe("day"));
    expect(within(screen.getByRole("navigation", { name: "Drill-down" })).getByText("2025-02").getAttribute("aria-current")).toBe("location");
  });

  it("shares the time window and cursor with a linked tab, ids and times only", async () => {
    Channel.all = [];
    vi.stubGlobal("BroadcastChannel", Channel);
    setLinkToken("b".repeat(32));
    try {
      stubExplorer();
      const chart = await openExplorer();
      await waitFor(() => expect(cellAt(chart, "2025-01-01T00:00:00.000Z")).toBeTruthy());
      fireEvent.click(cellAt(chart, "2025-01-01T00:00:00.000Z")!);
      await waitFor(() => expect(resolution().getAttribute("data-level")).toBe("month"));
      const ch = Channel.all.at(-1)!;
      const views = ch.posted.filter((m) => (m as { type: string }).type === "view") as Record<string, unknown>[];
      expect(views.at(-1)).toMatchObject({ type: "view", job_id: "job-1", subject: "subj-a", start: T("2025-01-01T00:00:00Z"), end: T("2026-01-01T00:00:00Z") });
      for (const m of ch.posted) expect(Object.keys(m as object).every((k) => ["type", "job_id", "subject", "start", "end", "cursor"].includes(k))).toBe(true);

      // the partner moves to February 2025: this tab follows without echoing it back
      const before = ch.posted.length;
      act(() => ch.onmessage!({ data: { type: "view", job_id: "job-1", subject: "subj-a", start: T("2025-02-01T00:00:00Z"), end: T("2025-03-01T00:00:00Z"), cursor: null } } as MessageEvent));
      await waitFor(() => expect(resolution().getAttribute("data-level")).toBe("day"));
      expect(ch.posted.length).toBe(before);
      expect(linkToken()).toBe("b".repeat(32));
    } finally {
      setLinkToken(null);
    }
  });
});
