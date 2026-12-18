// 11B: Commands tab. Record text renders escaped (never HTML, never auto-linked), flags/truncation/incomplete
// markers are shown, frequency keeps numerator/denominator and unknown history, the model summary is labelled a
// hypothesis or unavailable, and the timeline link opens that day. Structural, API-shaped fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { CommandRow, FrequencyView, ParsedCommand } from "../api/commands";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const J = "/investigations/job-1";
const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-04T00:00:00Z" };
const srcMod = mod("file_export", { provides: ["source.file_export"], ui_routes: ["/setup/sources/file_export"] });
const cmdMod = mod("commands", { provides: ["commands.parse", "commands.review"], ui_routes: ["/commands"] });

const runBody = {
  job_id: "job-1", run_id: "run-1", plan_hash: "h", state: "complete", attempt: 1, created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z", reason: null, case_id: "case-1", kind: "investigation.single_source",
  error_code: null, cancel_requested: false, windows_committed: 3, windows_total: 3,
  plan: { run_id: "run-1", purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a"], interval: IV,
          source_ids: ["src-1"], modules: ["core"], analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" },
};
const progress = { body: { job_id: "job-1", state: "complete", test: true, windows_committed: 3, windows_total: 3, usage: {},
                           error_code: null, cancel_requested: false, reason: null } };

const SCRIPT = "<script>alert(1)</script>";
const URL_TEXT = "https://h-1.internal/p-1";
const parsed: ParsedCommand = {
  record_id: "src-1:ev-2", family: "powershell", evidence_kind: "launch", executable: "powershell.exe",
  command_line: `powershell.exe -NoProfile -Command "${SCRIPT}" ${URL_TEXT} [redacted-secret]`,
  tokens: [
    { text: "powershell.exe", kind: "executable", cut: false }, { text: "-NoProfile", kind: "option", cut: false },
    { text: "-Command", kind: "option", cut: false }, { text: SCRIPT, kind: "inline", cut: false },
    { text: URL_TEXT, kind: "inline", cut: true },
  ],
  operators: [], script_refs: [{ kind: "url", value: URL_TEXT, via: null }],
  indicators: [{ code: "encoded_command", reason: "reason-1" }], truncation: ["source_flag"], incomplete: [],
  nested: [], lineage: { ancestors: ["src-1:ev-1"], links: ["pid_time"], incomplete: ["missing_parent"] },
};
const ROW: CommandRow = {
  timestamp: "2026-01-02T09:00:01Z", day: "2026-01-02", subject_ref: "subj-a", device_ref: "dev-1",
  shape: "powershell -noprofile -command <code>", parsed,
  link: { source_id: "src-1", source_event_id: "ev-2", raw_locator: "row:3", url: "https://viewer.internal/doc?loc=row%3A3" },
};
const PAGE = { job_id: "job-1", state: "available", reason: null, source_id: "src-1", interval: IV, subject: "subj-a", commands: [ROW],
               captures: [], captures_state: "not_mapped", lineage_basis: "page", without_process: 1, uncitable: 0, withheld: 0,
               next_cursor: null, truncated: false, returned: 2, warnings: [] };
const FREQ: FrequencyView = { job_id: "job-1", state: "available", reason: null, source_id: "src-1", subject: "subj-a", window: IV, comparison: [],
  history: "not_applicable", peers: "off", scanned_events: 2, max_scan_events: 100, shapes: [{
    shape: ROW.shape, family: "powershell", window: { numerator: 1, denominator: 3 }, history: null, first_seen: null,
    first_seen_in_run: null, peers: null }] };
const EVENTS = { job_id: "job-1", state: "available", reason: null, source_id: "src-1", interval: IV, next_cursor: null, truncated: false,
                 returned: 0, matched_total: null, withheld: 0, warnings: [], events: [] };

function stub(extra: Parameters<typeof stubApi>[0] = {}, modules = [core, srcMod, cmdMod]) {
  return stubApi({
    "/modules": { body: modulesResponse(modules) }, [J]: { body: runBody }, [`${J}/progress`]: progress,
    [`${J}/commands?subject=subj-a&limit=50`]: { body: PAGE },
    [`${J}/commands/frequency?subject=subj-a`]: { body: FREQ },
    [`${J}/timeline`]: { body: { job_id: "job-1", state: "available", interval: IV, source_ids: ["src-1"], days: [] } },
    [`${J}/deviations`]: { body: { job_id: "job-1", state: "not_run", total: 0, deviations: [] } },
    [`${J}/changes`]: { body: { job_id: "job-1", state: "not_run", total: 0, changes: [] } },
    [`${J}/candidates`]: { body: { job_id: "job-1", state: "not_run", review: null, candidates: [] } },
    [`${J}/cleanup`]: { body: { job_id: "job-1", job_state: "complete", ended: true, checked_at: "2026-01-05T00:00:00Z",
                                scratch: { state: "absent", bytes: null }, derived: [], findings: 0 } },
    [`${J}/events?source=src-1&window=2026-01-02&limit=50`]: { body: EVENTS },
    ...extra,
  });
}

async function openDetail() {
  renderAt(J);
  await userEvent.click(await screen.findByRole("tab", { name: "Commands" }));
  const table = await screen.findByRole("table", { name: /Parsed command launches/ });
  await userEvent.click(within(table).getByRole("button", { name: "Review" }));
  return screen.getByRole("region", { name: "Command detail" });
}

describe("commands tab", () => {
  it("renders record text escaped and never as links", async () => {
    stub();
    const detail = await openDetail();
    expect(document.querySelector("script")).toBeNull();
    expect(within(detail).getByText(parsed.command_line!, { selector: "pre" }).textContent).toContain(SCRIPT);
    expect(within(detail).getAllByText(SCRIPT).length).toBeGreaterThan(0);
    // The only anchor is the source's own link template; URLs inside the record stay text.
    const links = within(detail).getAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["https://viewer.internal/doc?loc=row%3A3"]);
    expect(within(detail).getAllByText(URL_TEXT).every((el) => el.closest("a") === null)).toBe(true);
    expect(within(detail).queryByRole("button", { name: /run|decode|execute/i })).toBeNull();
  });

  it("shows flags, truncation, incomplete markers, lineage and frequency with denominators", async () => {
    stub();
    renderAt(J);
    await userEvent.click(await screen.findByRole("tab", { name: "Commands" }));
    const table = await screen.findByRole("table", { name: /Parsed command launches/ });
    expect(within(table).getByText("encoded_command")).toBeTruthy();
    expect(within(table).getByText("Truncated")).toBeTruthy();
    expect(within(table).getByText("Incomplete")).toBeTruthy();
    expect(screen.getByText(/1 record\(s\) on this page carry no process data/)).toBeTruthy();
    await userEvent.click(within(table).getByRole("button", { name: "Review" }));
    const detail = screen.getByRole("region", { name: "Command detail" });
    expect(within(detail).getByText("truncated: source_flag")).toBeTruthy();
    expect(within(detail).getByText("incomplete: missing_parent")).toBeTruthy();
    expect(within(detail).getByText("may be cut")).toBeTruthy();
    expect(within(within(detail).getByRole("list", { name: "Parent chain" })).getByText("src-1:ev-1")).toBeTruthy();
    const facts = await screen.findByLabelText("Frequency comparison");
    expect(facts.textContent).toContain("1 of 3");
    expect(facts.textContent).toContain("nothing to compare");
    expect(facts.textContent).toMatch(/First seen in run\s*unknown/);
  });

  it("labels the model summary a hypothesis and shows the unavailable state", async () => {
    stub({ [`POST ${J}/commands/summary`]: { body: { state: "unavailable", reason: "route_not_configured", label: "model_hypothesis", summary: null } } });
    const detail = await openDetail();
    await userEvent.click(within(detail).getByRole("button", { name: "Summarize with model" }));
    expect((await within(detail).findByRole("status")).textContent).toMatch(/Model summary unavailable route_not_configured/);

    stub({ [`POST ${J}/commands/summary`]: { body: { state: "complete", reason: null, label: "model_hypothesis", summary: {
      label: "model_hypothesis", record_id: "src-1:ev-2", purpose_hypotheses: [{ purpose: "hyp-1", confidence: "low", basis: ["basis-1"] }],
      flag_notes: [{ code: "encoded_command", explanation: "note-1" }], benign_alternatives: ["alt-1"], uncertainty: "unc-1",
      model_provenance: { provider: "prov-1", model: "m-1", route: "primary", prompt_version: "commands.summary/1", produced_at: "2026-01-05T00:00:00Z" },
      produced_at: "2026-01-05T00:00:00Z" } } } });
    const again = await openDetail();
    await userEvent.click(within(again).getByRole("button", { name: "Summarize with model" }));
    const hyp = await within(again).findByLabelText("Model hypothesis");
    expect(within(hyp).getByText("Model hypothesis")).toBeTruthy();
    expect(hyp.textContent).toContain("hyp-1");
    expect(hyp.textContent).toContain("confidence low");
    expect(hyp.textContent).toContain("alt-1");
  });

  it("links to the day in the timeline", async () => {
    const fetch = stub();
    const detail = await openDetail();
    await userEvent.click(within(detail).getByRole("button", { name: "Show 2026-01-02 in the timeline" }));
    expect(await screen.findByRole("tab", { name: "Timeline", selected: true })).toBeTruthy();
    await screen.findByText(/2026-01-02 UTC/);
    expect(fetch.mock.calls.some(([u]) => String(u).includes("/events?source=src-1&window=2026-01-02"))).toBe(true);
  });

  it("hides the tab when the commands module is not available", async () => {
    stub({}, [core, srcMod, mod("commands", { status: "disabled" })]);
    renderAt(J);
    expect(await screen.findByRole("tab", { name: "Events" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Commands" })).toBeNull();
  });
});
