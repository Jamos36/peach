// 10A: timeline (gap vs zero, overlays, zoom keys, table alternative), ranked periods, evidence drawer, keep as
// finding, end run and cleanup, finding detail. Structural, API-shaped fixtures only (see AGENTS.md).
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { CandidateView, FindingView, ReviewView } from "../api/analysis";
import { SourceJump } from "../pages/timeline/EvidenceDrawer";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });
const J = "/investigations/job-1";
const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-05T00:00:00Z" };

function runBody(state = "complete") {
  return {
    job_id: "job-1", run_id: "run-1", plan_hash: "h", state, attempt: 1, created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z", reason: null, case_id: "case-1", kind: "investigation.single_source",
    error_code: null, cancel_requested: false, windows_committed: 3, windows_total: 4,
    plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a"], interval: IV,
            source_ids: ["src-1"], modules: ["core", "analytics"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" },
  };
}
const progress = (state: string) => ({ body: { job_id: "job-1", state, test: true, windows_committed: 3, windows_total: 4, usage: {},
                                               error_code: null, cancel_requested: false, reason: null } });

const day = (d: string, state: string, events: number | null, examined_by: string | null = null) => ({
  source_id: "src-1", day: d, state, events, examined_by, detailed_fallback: examined_by ? false : null, truncated: state === "examined" ? false : null,
  subjects_incomplete: null, invalid_rows: null, count_note: null,
});
const TIMELINE = { job_id: "job-1", state: "available", interval: IV, source_ids: ["src-1"], days: [
  day("2026-01-01", "examined", 3, "detailed"), day("2026-01-02", "not_committed", null),
  day("2026-01-03", "examined", 0, "aggregate"), day("2026-01-04", "examined", 5, "aggregate"),
] };
const dev = (d: string, label: string, z: number | null) => ({
  source_ids: ["src-1"], subject_ref: "subj-a", period: { start: `${d}T00:00:00Z`, end: `${d}T00:00:00Z` }, feature: "events", key: null,
  unit: null, value: 1, robust_z: z, abs_change: 2, label, reason: null, note: null, baseline: null, context: [], classification_hint: null, hint_reasons: [],
});
const DEVS = { job_id: "job-1", state: "available", run: { status: "stored" }, total: 3,
               deviations: [dev("2026-01-01", "scored", 4.2), dev("2026-01-03", "flat_baseline", null), dev("2026-01-04", "limited_support", null)] };
const CHANGES = { job_id: "job-1", state: "available", run: { status: "stored" }, total: 1, changes: [{
  source_id: "src-1", subject_ref: "subj-a", feature: "events", key: null, day: "2026-01-04", abs_change: 3, effect: 1.5,
  gap_days_between: 1, support_labels: [], classification_hint: "telemetry_change", hint_reasons: ["mapping_version_change"],
  context: [{ kind: "telemetry_change", type: "mapping_version_change", at: "2026-01-04T00:00:00Z", until: null, source_id: "src-1",
              subject_ref: null, detail: "1 -> 2", authority: "job_coverage" }],
}] };

const REF = { source_id: "src-1", source_event_id: "ev-4", raw_locator: "row:4" };
function cand(rank: number, d: string, review: Partial<ReviewView> = {}): CandidateView {
  return {
    candidate: {
      candidate_id: `cand-${rank}`, job_id: "job-1", rank, subject_ref: "subj-a", period: { start: `${d}T00:00:00Z`, end: `${d.slice(0, 8)}${String(Number(d.slice(8)) + 1).padStart(2, "0")}T00:00:00Z` },
      basis: "single_source", isolated: false,
      magnitude: { robust_z: rank === 1 ? null : 4.2, z_signal: null, abs_signal: null },
      persistence: { deviating_days: 1, span_days: 1, longest_run_days: 1 },
      corroboration: { independent_sources: 1, lineages: ["src-1"], sources: ["src-1"], features: ["events"], change_points: rank === 1 ? 1 : 0 },
      coverage: { state: "complete", gap_days: [] }, signals: [], change_points: [],
    },
    review: { state: "not_requested", reason: null, draft: null, reviewed_at: null, ...review },
    publishable: false, publication_block: "discovery_only",
  };
}
const CANDS = { job_id: "job-1", state: "available", review: { available: true, reason: null, top_k: 1 },
                candidates: [cand(1, "2026-01-04"), cand(2, "2026-01-01", { state: "outside_review_bound" })] };
const REVIEWED: ReviewView = { state: "complete", reason: null, reviewed_at: "2026-01-06T00:00:00Z", draft: {
  run_id: "run-1", period: { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" },
  claims: [{ claim: { text: "claim-1", kind: "observed", event_refs: [REF] }, count_check: "matched" }], unverified: [],
  uncertainty: "unc-1", alternative_explanations: ["alt-1"], missing_evidence: ["miss-1"], event_refs: [REF], scope_violations: [],
  events_retrieved: 1, model_provenance: { provider: "prov-1", model: "m-1", route: null, prompt_version: null, produced_at: "2026-01-06T00:00:00Z" },
} };
const EVENTS = { job_id: "job-1", state: "available", reason: null, source_id: "src-1", interval: IV, next_cursor: null, truncated: false,
                 returned: 1, matched_total: null, withheld: 0, warnings: [], events: [{
  timestamp: "2026-01-04T10:00:00Z", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a", action: "act-1",
  resource: "res-1", outcome: null, device_ref: null, process_name: null, mapping_version: "1",
  link: { ...REF, url: "https://viewer.internal/doc?loc=row%3A4" } }] };
const CLEANUP = (ended: boolean) => ({ body: { job_id: "job-1", job_state: ended ? "cancelled" : "running", ended, checked_at: "2026-01-06T00:00:00Z",
  scratch: ended ? { state: "absent", bytes: null } : { state: "present", bytes: 2048 }, findings: 0, derived: [
    { table: "checkpoints", rows: 3, without_expiry: 0, earliest_expiry: "2026-02-01T00:00:00Z", latest_expiry: "2026-02-01T00:00:00Z" },
    { table: "analytics_deviations", rows: 0, without_expiry: 0, earliest_expiry: null, latest_expiry: null }] } });

function stubRun(extra: Parameters<typeof stubApi>[0] = {}, state = "complete") {
  return stubApi({
    "/auth/me": { body: { user_id: "user-a", username: "user-a", roles: ["analyst"] } },
    "/modules": { body: modulesResponse([core, srcMod]) },
    [J]: { body: runBody(state) }, [`${J}/progress`]: progress(state), [`${J}/timeline`]: { body: TIMELINE },
    [`${J}/deviations`]: { body: DEVS }, [`${J}/changes`]: { body: CHANGES }, [`${J}/candidates`]: { body: CANDS },
    [`${J}/cleanup`]: CLEANUP(true), [`${J}/events?source=src-1&window=2026-01-04&limit=50`]: { body: EVENTS },
    ...extra,
  });
}

async function openRun() {
  renderAt(J);
  await userEvent.click(await screen.findByRole("button", { name: /Daily detail/ }));
  return (await screen.findByRole("group", { name: /Daily timeline/ })) as HTMLElement;
}

describe("timeline chart", () => {
  it("draws gaps as hatched no-coverage areas, never as bars, and marks measured zero and aggregate-only days", async () => {
    stubRun();
    const chart = await openRun();
    const gap = chart.querySelector('[data-kind="gap"][data-day="2026-01-02"]')!;
    expect(gap.querySelector("rect")!.getAttribute("fill")).toBe("url(#tl-hatch)");
    expect(gap.textContent).toMatch(/no coverage/);
    expect(chart.querySelector('[data-day="2026-01-02"][data-kind="bar"], [data-day="2026-01-02"][data-kind="zero"]')).toBeNull();
    expect(chart.querySelector('[data-kind="zero"][data-day="2026-01-03"]')).toBeTruthy();
    expect(chart.querySelector('[data-kind="bar"][data-day="2026-01-04"]')!.getAttribute("data-examined")).toBe("aggregate");
    expect(chart.querySelector('[data-kind="bar"][data-day="2026-01-01"]')!.getAttribute("data-examined")).toBe("detailed");
  });

  it("overlays deviation labels, change points with hints and context, and ranked windows", async () => {
    stubRun();
    const chart = await openRun();
    expect(chart.querySelector('[data-kind="deviation"][data-label="scored"] text')!.textContent).toBe("z 4.2");
    expect(chart.querySelector('[data-kind="deviation"][data-label="flat_baseline"] text')!.textContent).toBe("F");
    expect(chart.querySelector('[data-kind="deviation"][data-label="limited_support"] text')!.textContent).toBe("L");
    const change = chart.querySelector('[data-kind="change"]') as SVGGElement;
    expect(change.getAttribute("data-hint")).toBe("telemetry_change");
    expect(change.getAttribute("aria-label")).toMatch(/telemetry change.*Context: telemetry_change mapping_version_change 2026-01-04 \(1 -> 2\)/);
    act(() => change.focus());
    expect(screen.getByText(/^Change point 2026-01-04/, { selector: "#tl-readout" })).toBeTruthy();
    expect([...chart.querySelectorAll('[data-kind="candidate"]')].map((b) => b.getAttribute("data-rank"))).toEqual(["1", "2"]);
  });

  it("zooms and moves the focus day with the keyboard, synced with the UTC date inputs", async () => {
    stubRun();
    const chart = await openRun();
    const from = screen.getByLabelText("From (UTC)") as HTMLInputElement, to = screen.getByLabelText("to (UTC, inclusive)") as HTMLInputElement;
    expect([from.value, to.value]).toEqual(["2026-01-01", "2026-01-04"]);
    chart.focus();
    await userEvent.keyboard("{ArrowRight}+");
    expect([from.value, to.value]).toEqual(["2026-01-02", "2026-01-03"]); // half the span around the focus day
    await userEvent.keyboard("+");
    expect([from.value, to.value]).toEqual(["2026-01-02", "2026-01-02"]);
    expect(chart.querySelectorAll("[data-day]").length).toBeGreaterThan(0);
    expect(chart.querySelector('[data-day="2026-01-01"]')).toBeNull();
    await userEvent.keyboard("{ArrowRight}");
    expect([from.value, to.value]).toEqual(["2026-01-03", "2026-01-03"]);
    await userEvent.keyboard("-");
    expect(to.value > from.value).toBe(true);
    await userEvent.keyboard("0");
    expect([from.value, to.value]).toEqual(["2026-01-01", "2026-01-04"]);
    fireEvent.change(from, { target: { value: "2026-01-03" } });
    expect(chart.querySelector('[data-day="2026-01-01"]')).toBeNull();
    expect(chart.querySelector('[data-day="2026-01-04"]')).toBeTruthy();
  });

  it("offers a table with the same days and the coverage state per day", async () => {
    stubRun();
    await openRun();
    await userEvent.click(screen.getByRole("button", { name: "Table" }));
    const table = screen.getByRole("table", { name: /Daily timeline/ });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(4);
    expect(within(rows[1]!).getByText("No coverage (gap)")).toBeTruthy();
    expect(within(rows[1]!).getByText("gap")).toBeTruthy();
    expect(within(rows[1]!).queryByText("0")).toBeNull();
    expect(within(rows[2]!).getByText("aggregate counts only")).toBeTruthy();
    expect(within(rows[0]!).getByText("z 4.2")).toBeTruthy();
    expect(within(rows[3]!).getByText("events telemetry change")).toBeTruthy();
  });
});

describe("ranked periods and evidence", () => {
  it("lists windows in server order with separate components and no combined score", async () => {
    stubRun();
    await openRun();
    const list = screen.getByRole("list", { name: "Ranked periods" });
    const items = within(list).getAllByRole("listitem").filter((li) => li.parentElement === list);
    expect(items.map((li) => li.querySelector("strong")!.textContent)).toEqual(["#1", "#2"]);
    for (const c of ["Magnitude", "Persistence", "Corroboration", "Coverage"]) expect(within(items[0]!).getByText(c)).toBeTruthy();
    expect(within(items[0]!).getByText("no robust z")).toBeTruthy();
    expect(within(items[1]!).getByText("Outside review bound")).toBeTruthy();
    expect(within(items[1]!).queryByRole("button", { name: "Review with model" })).toBeNull();
    expect(list.textContent).not.toMatch(/score/i);
  });

  it("opens the drawer from a ranked window with a source jump, and from a review citation", async () => {
    let reviews = 0;
    stubRun({
      [`POST ${J}/candidates/cand-1/review`]: () => { reviews++; return { body: REVIEWED }; },
      [`${J}/evidence?source=src-1&locator=row%3A4&event_id=ev-4`]: { body: { job_id: "job-1", status: "found", reason: null, event: EVENTS.events[0], link: EVENTS.events[0]!.link } },
    });
    await openRun();
    const list = screen.getByRole("list", { name: "Ranked periods" });
    await userEvent.click(within(list).getAllByRole("button", { name: "Open evidence" })[0]!);
    const drawer = await screen.findByRole("complementary", { name: /Evidence: window #1/ });
    const jump = await within(drawer).findByRole("link", { name: "Open in source" });
    expect(jump.getAttribute("href")).toBe("https://viewer.internal/doc?loc=row%3A4");
    expect(jump.getAttribute("rel")).toBe("noopener noreferrer");
    await userEvent.click(within(drawer).getByRole("button", { name: "Look up" }));
    expect(await within(drawer).findByText("Found at the source")).toBeTruthy();

    await userEvent.click(within(list).getByRole("button", { name: "Review with model" }));
    expect(await within(list).findByText("claim-1")).toBeTruthy();
    expect(within(list).getByText("alt-1")).toBeTruthy();
    expect(within(list).getByText("miss-1")).toBeTruthy();
    expect(within(list).getByText("unc-1")).toBeTruthy();
    expect(reviews).toBe(1);
    await userEvent.click(within(list).getByRole("button", { name: "1 citation" }));
    const cited = await screen.findByRole("complementary", { name: /Claim 1 of window #1/ });
    expect(within(cited).getByText("row:4")).toBeTruthy();
  });

  it("shows an unavailable model review with its code and no text", async () => {
    stubRun({ [`POST ${J}/candidates/cand-1/review`]: { body: { state: "unavailable", reason: "review_unset", draft: null, reviewed_at: null } } });
    await openRun();
    const list = screen.getByRole("list", { name: "Ranked periods" });
    await userEvent.click(within(list).getByRole("button", { name: "Review with model" }));
    expect(await within(list).findByText("Review unavailable")).toBeTruthy();
    expect(within(list).getByText("review_unset")).toBeTruthy();
    expect(within(list).queryByText(/Claims/)).toBeNull();
  });

  it("renders a deep link as an anchor only for http(s)", () => {
    const link = (url: string | null) => ({ source_id: "src-1", source_event_id: null, raw_locator: "row:1", url });
    const { rerender } = render(<SourceJump link={link("javascript:alert(1)")} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("javascript:alert(1)")).toBeTruthy();
    rerender(<SourceJump link={link("file:///etc/x")} />);
    expect(screen.queryByRole("link")).toBeNull();
    rerender(<SourceJump link={link("http://viewer.internal/x")} />);
    expect(screen.getByRole("link").getAttribute("target")).toBe("_blank");
    rerender(<SourceJump link={link(null)} />);
    expect(screen.queryByRole("link")).toBeNull();
  });
});

describe("keep as finding", () => {
  it("requires a reason and evidence, and reuses one idempotency key per form", async () => {
    const posts: { key: string | null; body: Record<string, unknown> }[] = [];
    stubRun({
      [`POST ${J}/findings`]: (init) => {
        posts.push({ key: new Headers(init?.headers).get("Idempotency-Key"), body: JSON.parse(String(init?.body)) });
        return posts.length === 1 ? new Error("network") : { status: 201, body: { finding: { finding_id: "fnd-1", version: 1 } } };
      },
    });
    await openRun();
    await userEvent.click(within(screen.getByRole("list", { name: "Ranked periods" })).getAllByRole("button", { name: "Open evidence" })[0]!);
    const drawer = await screen.findByRole("complementary", { name: /Evidence: window #1/ });
    const keep = within(drawer).getByRole("button", { name: "Keep as finding" });
    await userEvent.click(keep);
    expect(within(drawer).getByText("Give the reason for keeping this finding.")).toBeTruthy();
    expect(within(drawer).getByText(/Select at least one event/)).toBeTruthy();
    expect(posts).toHaveLength(0);

    await userEvent.type(within(drawer).getByLabelText("Reason (required)"), "reason-1");
    await userEvent.click(await within(drawer).findByRole("checkbox", { name: /Use row:4 as finding evidence/ }));
    expect((within(drawer).getByLabelText("Severity (optional)") as HTMLSelectElement).value).toBe("");
    await userEvent.selectOptions(within(drawer).getByLabelText("Novelty (optional)"), "low");
    await userEvent.click(keep);
    expect(await within(drawer).findByRole("alert")).toBeTruthy(); // first attempt failed (unreachable)
    await userEvent.click(keep);
    expect(await within(drawer).findByRole("link", { name: "Open finding fnd-1" })).toBeTruthy();
    expect(posts).toHaveLength(2);
    expect(posts[0]!.key).toBeTruthy();
    expect(posts[1]!.key).toBe(posts[0]!.key);
    expect(posts[1]!.body).toEqual({ candidate_id: "cand-1", reason: "reason-1", claims: [], disposition: "pending", novelty: "low",
                                     evidence: [{ source_id: "src-1", source_event_id: "ev-4", raw_locator: "row:4" }] });
  });
});

describe("keep a finding without a ranked window (21B)", () => {
  async function openDay() {
    await openRun();
    await userEvent.click(screen.getByRole("button", { name: "Table" }));
    await userEvent.click(screen.getByRole("button", { name: "Open 2026-01-04" }));
    return await screen.findByRole("complementary", { name: /Evidence: 2026-01-04 UTC/ });
  }

  it("keeps analyst-selected events of a day as a finding with an analyst-selection basis", async () => {
    let sent: unknown = null;
    stubRun({
      [`POST ${J}/findings/selection`]: (init) => { sent = JSON.parse(String(init?.body)); return { status: 201, body: { finding: { finding_id: "fnd-9", version: 1 } } }; },
    });
    const drawer = await openDay();
    const form = within(drawer).getByRole("form", { name: /Keep as finding: subj-a, 2026-01-04 UTC/ });
    expect(within(form).getByText(/No ranked window covers this day/)).toBeTruthy();
    await userEvent.click(within(form).getByRole("button", { name: "Keep as finding" }));
    expect(within(form).getByText("Give the reason for keeping this finding.")).toBeTruthy();
    expect(within(form).getByText(/Select at least one event/)).toBeTruthy();
    await userEvent.type(within(form).getByLabelText("Reason (required)"), "reason-9");
    await userEvent.click(await within(drawer).findByRole("checkbox", { name: /Use row:4 as finding evidence/ }));
    await userEvent.click(within(form).getByRole("button", { name: "Keep as finding" }));
    expect(await within(drawer).findByRole("link", { name: "Open finding fnd-9" })).toBeTruthy();
    expect(sent).toEqual({ subject_ref: "subj-a", period: { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" },
                           reason: "reason-9", disposition: "pending",
                           evidence: [{ source_id: "src-1", source_event_id: "ev-4", raw_locator: "row:4" }] });
  });

  it("is not offered to a role that cannot write investigations", async () => {
    stubRun({ "/auth/me": { body: { user_id: "user-r", username: "rev-1", roles: ["alert_reviewer"] } } });
    const drawer = await openDay();
    await within(drawer).findByText(/Read live from the source/);
    expect(within(drawer).queryByRole("button", { name: "Keep as finding" })).toBeNull();
  });
});

describe("end run and cleanup", () => {
  it("ends a running run, then shows measured cleanup and expired evidence", async () => {
    let ended = false;
    stubRun({
      [`${J}/progress`]: () => progress(ended ? "cancelled" : "running"),
      [`POST ${J}/cancel`]: () => { ended = true; return { body: runBody("cancelled") }; },
      [`${J}/cleanup`]: () => CLEANUP(ended),
      [`${J}/events?source=src-1&window=2026-01-04&limit=50`]: () => ({ body: { ...EVENTS, events: [], state: ended ? "expired" : "available", reason: ended ? "run_data_expired" : null } }),
    }, "running");
    await openRun();
    expect(screen.queryByRole("region", { name: "Cleanup after the run" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "End run" }));
    const panel = await screen.findByRole("region", { name: "Cleanup after the run" });
    expect(await within(panel).findByText("Removed")).toBeTruthy();
    expect(within(panel).getByText("Ended: cancelled")).toBeTruthy();
    expect(within(panel).getByText("none remain")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "End run" })).toBeNull();
    await userEvent.click(within(screen.getByRole("list", { name: "Ranked periods" })).getAllByRole("button", { name: "Open evidence" })[0]!);
    const drawer = await screen.findByRole("complementary", { name: /Evidence/ });
    expect((await within(drawer).findByText(/run's data has expired/)).closest("[data-evidence-status]")!.getAttribute("data-evidence-status")).toBe("expired");
  });
});

describe("findings pages", () => {
  const view = (version: number, state: string, reason: string): FindingView => ({
    finding: { finding_id: "fnd-1", version, run_id: "run-1", subject_ref: "subj-a", period: { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" },
               claims: [{ text: reason, kind: "analyst_note", event_refs: [REF] }], event_refs: [REF], comparison: null, uncertainty: "unc-1",
               contrary_evidence: [], missing_evidence: ["coverage gap 2026-01-02 source src-1: not_committed"],
               disposition: { state: state as "pending", analyst: "user-a", decided_at: "2026-01-06T00:00:00Z", reason },
               model_provenance: null, severity: null, evidence_confidence: "medium", novelty: null },
    case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: cand(1, "2026-01-04").candidate, review_state: "not_requested",
    created_by: "user-1", created_at: "2026-01-06T00:00:00Z", expires_at: null, latest_version: 2, publishable: false, publication_block: "discovery_only",
  });

  it("lists case findings and opens a finding with versions and live evidence status", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
      "/cases/case-1/findings": { body: [view(2, "confirmed", "reason-2")] },
      "/findings/fnd-1/versions": { body: [view(1, "pending", "reason-1"), view(2, "confirmed", "reason-2")] },
      "/findings/fnd-1/evidence": { body: { finding_id: "fnd-1", version: 2, job_id: "job-1", total: 1, offset: 0, items: [
        { ref: REF, claims: [0], status: "expired", reason: "run_data_expired", link: null, event: null }] } },
    });
    renderAt("/findings");
    const table = await screen.findByRole("table", { name: "Retained findings" });
    await userEvent.click(within(table).getByRole("link", { name: "Open" }));
    expect(await screen.findByText("Evidence status")).toBeTruthy();
    const ev = await screen.findByRole("list", { name: "Evidence references" });
    expect(within(ev).getByText("Expired")).toBeTruthy();
    expect(within(ev).getByText("run_data_expired")).toBeTruthy();
    expect(screen.getAllByText("reason-1").length).toBeGreaterThan(0);
    expect(screen.getAllByText("reason-2").length).toBeGreaterThan(0);
    const facts = within(document.querySelector(".facts") as HTMLElement);
    expect(facts.getByText("Evidence confidence").nextElementSibling!.textContent).toBe("medium");
    expect(facts.getByText("Severity").nextElementSibling!.textContent).toBe("not set");
    expect(facts.getByText("Reason").nextElementSibling!.textContent).toBe("reason-2");
    expect(screen.getByRole("table").querySelectorAll("tbody tr")).toHaveLength(2);
    await userEvent.selectOptions(screen.getByLabelText("Version"), "1");
    expect(facts.getByText("Reason").nextElementSibling!.textContent).toBe("reason-1");
  });
});

