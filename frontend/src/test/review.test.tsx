// 10C: evidence refresh states, version diff rendering, selection kept across progressive loads, and the budget
// stop banner with a scoped, analyst-started resume. Structural, API-shaped fixtures only (AGENTS.md "Test fixtures").
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Claim, EventRef, FindingView, Summary } from "../api/analysis";
import type { BudgetsView, CoverageView } from "../api/client";
import type { RefreshItem, SequencesView, UsageView } from "../api/review";
import { BudgetStop } from "../pages/review/BudgetStop";
import { DeepReview } from "../pages/review/DeepReview";
import { EvidenceRefresh } from "../pages/review/EvidenceRefresh";
import { budgetStop, compareSnapshots, diffVersions, forgetAll, previousFor, remember } from "../pages/review/model";
import { VersionCompare } from "../pages/review/VersionCompare";

type Handler = (init: RequestInit | undefined, url: URL) => { status?: number; body: unknown } | Promise<{ status?: number; body: unknown }>;

/** fetch stub keyed by "METHOD /path" (query ignored). Unlisted: 404 envelope. Records every call. */
function route(table: Record<string, Handler>) {
  const calls: { key: string; body: unknown }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://x");
    const key = `${init?.method ?? "GET"} ${url.pathname.replace(/^\/api\/v1/, "")}`;
    calls.push({ key, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const h = table[key];
    if (!h) return new Response(JSON.stringify({ code: "http_404", message: "Not Found" }), { status: 404 });
    const r = await h(init, url);
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200 });
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

const ref = (loc: string): EventRef => ({ source_id: "src-1", source_event_id: null, raw_locator: loc });
const FP = (c: string) => c.repeat(64);
const item = (loc: string, state: RefreshItem["state"], fingerprint: string | null, previous: string | null = null): RefreshItem => ({
  ref: ref(loc), status: state === "expired" ? "expired" : fingerprint ? "found" : "not_found", state, fingerprint, previous, reason: null,
});

beforeEach(() => forgetAll());

// Evidence refresh ---------------------------------------------------------------------------------------------

describe("evidence refresh", () => {
  it("sends only references and digests, then states unchanged, changed and expired on a repeated retrieval", async () => {
    let round = 0;
    const calls = route({
      "POST /investigations/job-1/evidence/refresh": () => {
        round += 1;
        const items = round === 1
          ? [item("row:1", "recorded", FP("a")), item("row:2", "recorded", FP("b")), item("row:3", "recorded", FP("c"))]
          : [item("row:1", "unchanged", FP("a"), FP("a")), item("row:2", "changed", FP("d"), FP("b")), item("row:3", "expired", null, FP("c"))];
        return { body: { job_id: "job-1", checked_at: "2026-01-05T00:00:00Z", items } };
      },
    });
    render(<EvidenceRefresh jobId="job-1" refs={[ref("row:1"), ref("row:2"), ref("row:3")]} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Refresh evidence (3)" }));
    expect(await screen.findAllByText("Retrieved (first look; nothing to compare yet)")).toHaveLength(3);
    expect(calls[0]!.body).toEqual({ refs: [ref("row:1"), ref("row:2"), ref("row:3")], previous: [] });

    await user.click(screen.getByRole("button", { name: "Refresh evidence (3)" }));
    expect(await screen.findByText("Changed at the source since last retrieval")).toBeTruthy();
    expect(screen.getByText("Unchanged since last retrieval")).toBeTruthy();
    expect(screen.getByText("Expired")).toBeTruthy();
    const second = calls[1]!.body as { refs: EventRef[]; previous: { ref: EventRef; fingerprint: string }[] };
    expect(second.previous).toEqual([
      { ref: ref("row:1"), fingerprint: FP("a") }, { ref: ref("row:2"), fingerprint: FP("b") }, { ref: ref("row:3"), fingerprint: FP("c") },
    ]);
    expect(Object.keys(second).sort()).toEqual(["previous", "refs"]); // references and digests only
    const list = screen.getByRole("list", { name: "Refreshed references" });
    expect(within(list).getAllByRole("listitem").map((li) => li.getAttribute("data-refresh-state"))).toEqual(["unchanged", "changed", "expired"]);
  });

  it("keeps the last seen digest of a record that later disappears", () => {
    remember("job-1", [item("row:1", "recorded", FP("a"))]);
    remember("job-1", [item("row:1", "missing", null, FP("a"))]);
    expect(previousFor("job-1", [ref("row:1"), ref("row:2")])).toEqual([{ ref: ref("row:1"), fingerprint: FP("a") }]);
    expect(previousFor("job-2", [ref("row:1")])).toEqual([]);
  });
});

// Version comparison ---------------------------------------------------------------------------------------------

const claim = (text: string, kind: Claim["kind"] = "observed", over: Partial<Claim> = {}): Claim => ({ text, kind, event_refs: [], ...over });

function version(v: number, claims: Claim[], over: Partial<FindingView["finding"]> = {}): FindingView {
  return {
    finding: {
      finding_id: "f-1", version: v, run_id: "run-1", subject_ref: "subj-a",
      period: { start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" }, claims, event_refs: [], comparison: null,
      uncertainty: "uncertainty-a", contrary_evidence: [], missing_evidence: [],
      disposition: { state: "pending", analyst: null, decided_at: null, reason: null }, model_provenance: null,
      severity: null, evidence_confidence: null, novelty: null, ...over,
    },
    case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: {} as FindingView["basis"], review_state: "complete",
    created_by: "user-1", created_at: "2026-01-03T00:00:00Z", expires_at: null, latest_version: 2, publishable: false,
    publication_block: "publication_off",
  };
}

describe("version comparison", () => {
  const v1 = version(1, [claim("claim-a", "observed", { event_refs: [ref("row:1")] }), claim("claim-b", "hypothesis")]);
  const v2 = version(2, [claim("claim-a", "observed", { event_refs: [ref("row:2")], verification: "supported" }), claim("claim-c", "analyst_note")],
                     { disposition: { state: "confirmed", analyst: "user-1", decided_at: "2026-01-04T00:00:00Z", reason: "reason-a" } });

  it("diffs claims by identity, not position", () => {
    const d = diffVersions(v1, v2);
    expect(d.claimsAdded.map((c) => c.text)).toEqual(["claim-c"]);
    expect(d.claimsRemoved.map((c) => c.text)).toEqual(["claim-b"]);
    expect(d.labels.map((l) => [l.claim.text, l.from, l.to])).toEqual([["claim-a", "unchecked", "supported"]]);
    expect(d.refsAdded).toEqual([ref("row:2")]);
    expect(d.refsRemoved).toEqual([ref("row:1")]);
    expect(d.fields.map((f) => f.label)).toEqual(["Disposition", "Disposition reason"]);
  });

  it("renders the changes and the challenge results recorded between the versions", async () => {
    route({
      "GET /findings/f-1/challenges": () => ({
        body: {
          finding_id: "f-1", latest_version: 2, consequential: [], model: { available: false, reason: null }, deepen: null,
          records: [{
            record_id: "rec-1", finding_id: "f-1", kind: "challenge", base_version: 1, result_version: 2, analyst: "user-1",
            at: "2026-01-04T00:00:00Z", reason: null, consequential: [], interval: null, requested: null, clipped: false, context: [],
            refs: [], outcomes: [{ claim: 1, text: "claim-b", deterministic: { claim: 1, outcome: "unresolved", reasons: [], notes: [] }, model: null,
                                   final: "unresolved", reason: null, action: "removed" }],
            model: { state: "not_configured", reason: null, draft: null }, decision: null,
          }],
        },
      }),
    });
    render(<VersionCompare versions={[v1, v2]} />);
    const dl = screen.getByLabelText("Changes from version 1 to 2");
    expect(within(dl).getByText("Claims added")).toBeTruthy();
    expect(within(dl).getByText("claim-c").closest("li")!.getAttribute("data-diff")).toBe("added");
    expect(within(dl).getByText("claim-b").closest("li")!.getAttribute("data-diff")).toBe("removed");
    expect(within(dl).getByText("unchecked → supported")).toBeTruthy();
    expect(within(dl).getByText("Hypothesis")).toBeTruthy(); // kinds stay labeled
    const results = await screen.findByRole("list", { name: "Challenge results" });
    expect(within(results).getByText(/1 removed/)).toBeTruthy();
  });

  it("degrades when the challenge history is not on this server", async () => {
    route({});
    render(<VersionCompare versions={[v1, v2]} />);
    expect(await screen.findByText("Challenge history is not available on this server.")).toBeTruthy();
  });
});

// Summary snapshots --------------------------------------------------------------------------------------------

describe("summary snapshot comparison", () => {
  const s = (events: number | null, state = "examined"): Summary => ({
    summary_id: "sum-1", level: "daily", subject_ref: "subj-a", period: { start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" },
    events, complete: true, sources: [], flags: [], unavailable: [],
    windows: [{ source_id: "src-1", start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z", state, events, reason: null, available: true, unavailable_reason: null }],
  });
  it("labels windows changed between loads; the first load labels nothing", () => {
    expect(compareSnapshots(null, [s(3)]).size).toBe(0);
    expect([...compareSnapshots([s(3)], [s(3)]).values()]).toEqual(["unchanged"]);
    expect([...compareSnapshots([s(3)], [s(5)]).values()]).toEqual(["changed"]);
    expect([...compareSnapshots([s(null, "not_committed")], [s(4)]).values()]).toEqual(["changed"]);
  });
});

// Deep review: selection across progressive loads -------------------------------------------------------------

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

const SEQUENCES: SequencesView = {
  job_id: "job-1", state: "available",
  run: {
    job_id: "job-1", selection: { eligible: 3, selected: ["2026-01-01"], sampled: false, method: "all" },
    reads: [], unresolved_events: 0,
    subjects: [{ subject_ref: "subj-a", days: 9, events: 30, status: "mined", rare_total: 1, rare_truncated: false,
                 rare: [{ tokens: ["act-1", "act-2"], support_days: 1, occurrences: 1, days: ["2026-01-01"], refs: [ref("row:1"), ref("row:7")] }] }],
  },
};

describe("deep review", () => {
  it("keeps selected events, claims and a note in progress while sections arrive and reload", async () => {
    const seq = deferred<{ body: unknown }>();
    let summaryLoads = 0;
    route({
      "GET /investigations/job-1/summaries": () => {
        summaryLoads += 1;
        return { body: { job_id: "job-1", state: "available", reason: null, level: "daily", window: null, window_clipped: false, total: 0, offset: 0, summaries: [], statement: "statement-a" } };
      },
      "GET /investigations/job-1/sequences": () => seq.promise,
    });
    render(<DeepReview jobId="job-1" subject="subj-a" period={{ start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" }}
                       cited={[ref("row:1")]} claims={[claim("claim-a", "hypothesis", { event_refs: [ref("row:3")] })]} />);
    const user = userEvent.setup();
    const cited = within(screen.getByRole("list", { name: "Cited events" }));
    await user.click(cited.getByRole("checkbox"));
    await user.click(within(screen.getByRole("list", { name: "Claims" })).getByRole("checkbox"));
    await user.type(screen.getByLabelText(/Note on this period/), "note-a");
    expect(screen.getByRole("status", { name: "Selection" }).textContent).toContain("1 event, 1 claim");

    await act(async () => seq.resolve({ body: SEQUENCES })); // a late section arrives
    const rare = within(await screen.findByRole("list", { name: "Rare sequences" }));
    const boxes = rare.getAllByRole("checkbox") as HTMLInputElement[];
    expect(boxes.map((b) => b.checked)).toEqual([true, false]); // row:1 is the same event: shown selected
    expect((cited.getByRole("checkbox") as HTMLInputElement).checked).toBe(true);
    await user.click(boxes[1]!);

    await user.click(screen.getByRole("button", { name: "Reload sections" })); // results replaced underneath
    await vi.waitFor(() => expect(summaryLoads).toBe(2));
    expect(screen.getByRole("status", { name: "Selection" }).textContent).toContain("2 events, 1 claim");
    expect((screen.getByLabelText(/Note on this period/) as HTMLTextAreaElement).value).toBe("note-a");
    // Refresh covers the selected events and those cited by selected claims.
    expect(screen.getByRole("button", { name: "Refresh evidence (3)" })).toBeTruthy();
    // Layers stay separate.
    expect(document.querySelectorAll('[data-layer="hypothesis"]').length).toBe(1);
    expect(document.querySelectorAll('[data-layer="note"]').length).toBe(1);
  });
});

// Budget stop ---------------------------------------------------------------------------------------------------

const BUDGETS: BudgetsView = {
  job_id: "job-1", state: "partial", original: { max_rows: 100 }, current: { max_rows: 100 }, revision: 0, plan_hash: "hash-1",
  rows_spent: 100, sources: [{ source_id: "src-1", queries: 3, transfer_bytes: 900 }], revisions: [], can_revise: true, applies: "next_start",
};
const COVERAGE = {
  job_id: "job-1", state: "available", sources: [],
  windows: [
    { source_id: "src-1", start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z", state: "examined", committed_at: null, events: 3 },
    { source_id: "src-1", start: "2026-01-02T00:00:00Z", end: "2026-01-03T00:00:00Z", state: "not_committed", committed_at: null, events: null },
    { source_id: "src-1", start: "2026-01-03T00:00:00Z", end: "2026-01-04T00:00:00Z", state: "not_committed", committed_at: null, events: null },
  ],
} as unknown as CoverageView;
const USAGE: UsageView = {
  job_id: "job-1", totals: { requests: 0, input_tokens: 0, output_tokens: 0, tool_calls: 0, model_ms: 0, unmeasured_requests: 0 },
  budget: { tokens: null, requests: null, tokens_remaining: null, requests_remaining: null },
};

describe("budget stop", () => {
  const base = {
    "GET /investigations/job-1/budgets": () => ({ body: BUDGETS }),
    "GET /investigations/job-1/coverage": () => ({ body: COVERAGE }),
    "GET /investigations/job-1/usage": () => ({ body: USAGE }),
  } satisfies Record<string, Handler>;

  it("shows measured spend against limits and remaining days, and resumes only after a revision the analyst starts", async () => {
    const calls = route({
      ...base,
      "PATCH /investigations/job-1/budgets": () => ({ body: { ...BUDGETS, revision: 1, current: { max_rows: 200 } } }),
      "POST /investigations/job-1/resume": () => ({ body: { job_id: "job-1", state: "queued" } }),
    });
    const changed = vi.fn();
    render(<BudgetStop jobId="job-1" state="partial" errorCode="budget_exhausted" reason="1 of 3 windows committed"
                       windowsCommitted={1} windowsTotal={3} onChanged={changed} />);
    expect(screen.getByRole("heading", { name: "Stopped at a source budget" })).toBeTruthy();
    expect(screen.getByText(/2 windows not committed/)).toBeTruthy();
    const table = await screen.findByRole("table", { name: "Measured spend and limits" });
    expect(within(table).getByText("Rows read (run)").closest("tr")!.hasAttribute("data-at-limit")).toBe(true);
    expect(await screen.findByText("2026-01-02")).toBeTruthy();
    expect(screen.getByText("2026-01-03")).toBeTruthy();
    expect(calls.some((c) => c.key.endsWith("/resume"))).toBe(false); // never resumes on its own

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Resume with revised budget…" }));
    expect(screen.getByText(/resumes the 2 windows not yet committed/)).toBeTruthy();
    await user.type(screen.getByLabelText("Max rows"), "50");
    await user.click(screen.getByRole("button", { name: "Save revision and resume" }));
    expect(screen.getByText(/can only be raised/)).toBeTruthy();
    expect(calls.some((c) => c.key.startsWith("PATCH"))).toBe(false);

    await user.clear(screen.getByLabelText("Max rows"));
    await user.type(screen.getByLabelText("Max rows"), "200");
    await user.type(screen.getByLabelText("Reason for the revision"), "reason-a");
    await user.click(screen.getByRole("button", { name: "Save revision and resume" }));
    await vi.waitFor(() => expect(changed).toHaveBeenCalled());
    const writes = calls.filter((c) => !c.key.startsWith("GET"));
    expect(writes.map((c) => c.key)).toEqual(["PATCH /investigations/job-1/budgets", "POST /investigations/job-1/resume"]);
    expect(writes[0]!.body).toEqual({ budgets: { max_rows: 200 }, reason: "reason-a", expected_revision: 0 });
  });

  it("retries only the resume when the revision was saved but the resume failed", async () => {
    let resumes = 0;
    const calls = route({
      ...base,
      "PATCH /investigations/job-1/budgets": () => ({ body: { ...BUDGETS, revision: 1 } }),
      "POST /investigations/job-1/resume": () => (++resumes === 1
        ? { status: 409, body: { code: "illegal_transition", message: "m" } } : { body: { job_id: "job-1", state: "queued" } }),
    });
    render(<BudgetStop jobId="job-1" state="partial" errorCode="budget_exhausted" reason={null} windowsCommitted={1} windowsTotal={null} onChanged={() => {}} />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Resume with revised budget…" }));
    await user.type(screen.getByLabelText("Max rows"), "200");
    await user.type(screen.getByLabelText("Reason for the revision"), "reason-a");
    await user.click(screen.getByRole("button", { name: "Save revision and resume" }));
    expect(await screen.findByText(/Not resumed/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Resume" }));
    await vi.waitFor(() => expect(resumes).toBe(2));
    expect(calls.filter((c) => c.key.startsWith("PATCH"))).toHaveLength(1);
  });

  it("offers a revised model budget on a model budget stop, and stays hidden for other stops", async () => {
    const calls = route({ ...base, "GET /investigations/job-1/usage": () => ({ body: { ...USAGE, totals: { ...USAGE.totals, input_tokens: 600, output_tokens: 400, requests: 4 }, budget: { tokens: 1000, requests: null, tokens_remaining: 0, requests_remaining: null } } }),
      "GET /investigations/job-1/budgets": () => ({ body: { ...BUDGETS, original: { max_tokens: 1000 }, current: { max_tokens: 1000 }, tokens_spent: 1000, model_requests_spent: 4 } }),
      "PATCH /investigations/job-1/budgets": () => ({ body: { ...BUDGETS, revision: 1 } }),
      "POST /investigations/job-1/resume": () => ({ body: { job_id: "job-1", state: "queued" } }) });
    const changed = vi.fn();
    const { rerender } = render(<BudgetStop jobId="job-1" state="partial" errorCode="inference_budget_exhausted" reason={null} windowsCommitted={1} windowsTotal={3} onChanged={changed} />);
    expect(screen.getByRole("heading", { name: "Stopped at the model budget" })).toBeTruthy();
    expect(within(await screen.findByRole("table")).getByText("Model tokens").closest("tr")!.hasAttribute("data-at-limit")).toBe(true);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Resume with revised budget…" }));
    // only the model budgets are offered for a model budget stop
    expect(screen.getByLabelText("Max model tokens")).toBeTruthy();
    expect(screen.getByLabelText("Max model requests")).toBeTruthy();
    expect(screen.queryByLabelText("Max rows")).toBeNull();
    await user.type(screen.getByLabelText("Max model tokens"), "2000");
    await user.type(screen.getByLabelText("Reason for the revision"), "reason-m");
    await user.click(screen.getByRole("button", { name: "Save revision and resume" }));
    await vi.waitFor(() => expect(changed).toHaveBeenCalled());
    const writes = calls.filter((c) => !c.key.startsWith("GET"));
    expect(writes[0]!.body).toEqual({ budgets: { max_tokens: 2000 }, reason: "reason-m", expected_revision: 0 });
    rerender(<BudgetStop jobId="job-1" state="paused" errorCode="analyst_paused" reason={null} windowsCommitted={1} windowsTotal={3} onChanged={() => {}} />);
    expect(screen.queryByRole("heading", { name: /Stopped|Paused at/ })).toBeNull();
    expect(budgetStop({ state: "paused", error_code: "scratch_quota_exceeded" })).toBe("server_limit");
    expect(budgetStop({ state: "complete", error_code: "budget_exhausted" })).toBeNull();
  });
});
