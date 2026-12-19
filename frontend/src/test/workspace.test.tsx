// 02C: configurable dashboard from real API data, themes with checked contrast, saved views restored only after the
// server's scope recheck, bookmarks rechecked on open, linked windows carrying ids and times only, a browser
// storage allowlist, and table alternatives for charts. Structural, API-shaped fixtures only (see AGENTS.md).
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import css from "../styles.css?raw";
import { App } from "../App";
import type { Workspace } from "../workspace/api";
import { linkToken, postLink, sanitizeLink, setLinkToken } from "../workspace/linked";
import { enforceStoragePolicy, isAllowedEntry, readPref, STORAGE_ALLOWLIST, writePref } from "../workspace/storage";
import { applyTheme, contrastRatio, resolveTheme } from "../workspace/theme";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const alertsMod = mod("alerts", { ui_routes: ["/alerts"], analyses: ["manual alerts"], provides: ["alerts.manual"] });
const srcMod = mod("file_export", { provides: ["source.file_export"] });
const CASE = { case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" };

function ws(over: Partial<Workspace> = {}): Workspace {
  return { layout: ["my_investigations", "runs_attention", "alerts_queue", "findings_review", "source_status", "bookmarks"],
           theme: "system", active_views: {}, views: [], bookmarks: [], ...over };
}

function run(id: string, state: string, over: Record<string, unknown> = {}) {
  return {
    job_id: id, run_id: `run-${id}`, plan_hash: "h", state, attempt: 1, created_at: "2026-01-02T00:00:00Z", updated_at: "2026-01-02T00:00:00Z",
    reason: null, case_id: "case-1", kind: "investigation.single_source", error_code: null, cancel_requested: false, windows_committed: 1, windows_total: 2,
    plan: { run_id: `run-${id}`, purpose: "reason-a", actor: "user-a", scope_ref: "scope-1", subject_ids: ["subj-a"],
            interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" }, source_ids: ["src-1"], modules: ["core"],
            analysis_mode: "survey", budgets: {}, test: true, config_hash: "h" },
    ...over,
  };
}

const finding = (id: string, state: string) => ({
  finding: { finding_id: id, version: 1, subject_ref: "subj-a", period: { start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" },
             disposition: { state, analyst: null, decided_at: null, reason: null }, claims: [], contrary_evidence: [], missing_evidence: [],
             comparison: null, uncertainty: "u", severity: null, evidence_confidence: null, novelty: null, model_provenance: null },
  case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: {}, review_state: "not_requested", created_by: "user-1",
  created_at: "2026-01-03T00:00:00Z", expires_at: null, latest_version: 1, publishable: false, publication_block: "discovery_only",
});

const paths = (fetch: ReturnType<typeof stubApi>) =>
  fetch.mock.calls.map(([u, init]) => `${(init as RequestInit | undefined)?.method ?? "GET"} ${String(u).replace(/^\/api\/v1/, "")}`);

afterEach(() => {
  setLinkToken(null);
  sessionStorage.clear();
  delete document.documentElement.dataset.theme;
});

// --- dashboard ----------------------------------------------------------------------------------------------

describe("dashboard", () => {
  function stubDashboard(extra: Parameters<typeof stubApi>[0] = {}) {
    return stubApi({
      // an analyst: every dashboard widget's list is readable (widgets follow permissions)
      "/auth/me": { body: { user_id: "user-1", username: "user-a", roles: ["analyst"] } },
      "/modules": { body: modulesResponse([core, srcMod, alertsMod]) },
      "/workspace": { body: ws() },
      "/investigations": { body: [run("job-1", "running"), run("job-2", "paused", { reason: "budget_stop", error_code: "budget_exhausted" }),
                                  run("job-3", "complete"), run("job-4", "partial")] },
      "/alerts": { body: { total: 3, production_enabled: false, groups: [
        { subject_ref: "subj-a", day: "2026-01-04", rule: "manual", count: 3, by_status: { draft: 2, in_review: 1 }, alerts: [] }] } },
      "/cases": { body: [CASE] },
      "/cases/case-1/findings": { body: [finding("fnd-1", "pending"), finding("fnd-2", "confirmed"), finding("fnd-3", "needs_context")] },
      "/sources/status": { body: [{ id: "src-1", kind: "file_export", name: "source-1", state: "disconnected", module_status: "available",
                                    last_success_at: null, last_failure_at: "2026-01-02T00:00:00Z", last_failure_code: "unreachable",
                                    affected_analyses: [], investigations: [] }] },
      ...extra,
    });
  }

  const widget = (title: string) => screen.getByRole("heading", { level: 2, name: title }).closest("section")! as HTMLElement;

  it("builds every widget from the API lists only, with chart and table alternatives", async () => {
    stubDashboard();
    renderAt("/");
    await screen.findByRole("heading", { level: 2, name: "My open investigations" });
    const mine = widget("My open investigations");
    await within(mine).findByRole("img", { name: /Open runs by state: Running 1 runs, Paused 1 runs\./ });
    expect(within(mine).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(
      expect.arrayContaining(["/investigations/job-1", "/investigations/job-2"]));
    expect(mine.textContent).not.toContain("Complete"); // ended runs are not open
    await userEvent.click(within(mine).getByRole("button", { name: "Table" }));
    const table = within(mine).getByRole("table");
    expect(within(table).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["Running1", "Paused1"]);

    const attention = widget("Runs needing attention");
    expect(await within(attention).findByText("budget_exhausted")).toBeTruthy();
    expect(within(attention).getAllByRole("listitem")).toHaveLength(2); // paused and partial

    const alerts = widget("Alert queue");
    expect(await within(alerts).findByRole("img", { name: "Alerts by status: Draft (local) 2 alerts, In review 1 alerts." })).toBeTruthy();

    const findings = widget("Findings awaiting a decision");
    await within(findings).findByRole("img", { name: /Pending 1 findings, Needs context 1 findings/ });
    expect(within(findings).getAllByRole("listitem")).toHaveLength(2); // confirmed is decided

    const sources = widget("Source status");
    expect(await within(sources).findByText("Disconnected")).toBeTruthy();
    expect(sources.textContent).toContain("never answered");
  });

  it("shows real empty states without counters when the lists are empty", async () => {
    stubDashboard({ "/investigations": { body: [] }, "/alerts": { body: { total: 0, production_enabled: false, groups: [] } },
                    "/cases": { body: [] }, "/sources/status": { body: [] } });
    renderAt("/");
    expect(await screen.findByText("No open investigations in your cases.")).toBeTruthy();
    expect(await screen.findByText("No alerts in your cases.")).toBeTruthy();
    expect(await screen.findByText("No retained findings awaiting a decision.")).toBeTruthy();
    expect(await screen.findByText(/No source is configured/)).toBeTruthy();
    expect(screen.getByText(/No bookmarks yet/)).toBeTruthy();
    expect(screen.getByRole("main").textContent).not.toMatch(/\d/);
  });

  it("removes and reorders widgets and saves the layout to the account", async () => {
    let saved: unknown = null;
    stubDashboard({ "PUT /workspace/preferences": (init) => {
      saved = JSON.parse(String(init!.body));
      return { body: ws({ layout: (saved as { layout: Workspace["layout"] }).layout }) };
    } });
    renderAt("/");
    await userEvent.click(await screen.findByRole("button", { name: "Customize dashboard" }));
    await userEvent.click(screen.getByRole("button", { name: "Remove Alert queue" }));
    await waitFor(() => expect(saved).toMatchObject({ layout: ["my_investigations", "runs_attention", "findings_review", "source_status", "bookmarks"] }));
    expect(screen.queryByRole("heading", { level: 2, name: "Alert queue" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Move Bookmarks up" }));
    await waitFor(() => expect((saved as { layout: string[] }).layout.slice(-2)).toEqual(["bookmarks", "source_status"]));
    expect(saved).not.toHaveProperty("views"); // preferences only
  });

  it("omits a widget whose module is unavailable", async () => {
    const fetch = stubDashboard({ "/modules": { body: modulesResponse([core, srcMod]) } });
    renderAt("/");
    await screen.findByRole("heading", { level: 2, name: "My open investigations" });
    expect(screen.queryByRole("heading", { level: 2, name: "Alert queue" })).toBeNull();
    expect(paths(fetch).some((p) => p.startsWith("GET /alerts"))).toBe(false);
  });
});

// --- themes -------------------------------------------------------------------------------------------------

function tokens(selector: string): Record<string, string> {
  const at = css.indexOf(`${selector} {`);
  if (at < 0) throw new Error(`no block ${selector}`);
  const body = css.slice(at, css.indexOf("}", at));
  return Object.fromEntries([...body.matchAll(/--([a-z0-9-]+):\s*([^;]+);/g)].map((m) => [m[1]!, m[2]!.trim()]));
}

function theme(name: "light" | "dark" | "high-contrast"): (t: string) => string {
  const vars = { ...tokens(":root"), ...(name === "light" ? {} : tokens(`:root[data-theme="${name}"]`)) };
  const get = (t: string): string => {
    const v = vars[t];
    if (!v) throw new Error(`token --${t} missing in ${name}`);
    const ref = /^var\(--([a-z0-9-]+)\)$/.exec(v);
    return ref ? get(ref[1]!) : v;
  };
  return get;
}

// [foreground, background]: text pairs need AA (4.5:1; 7:1 in high contrast); marks and focus need 3:1.
const TEXT_PAIRS = [
  ["text", "surface"], ["text", "panel"], ["muted", "panel"], ["muted", "surface"], ["accent", "panel"], ["accent", "surface"],
  ["on-accent", "accent"], ["on-pressed", "pressed-bg"], ["ok-fg", "ok-bg"], ["warn-fg", "warn-bg"], ["off-fg", "off-bg"],
  ["danger", "danger-bg"], ["danger", "panel"], ["text", "table-head"], ["text", "row-hover"], ["text", "row-focus"],
  ["muted", "off-bg"], ["navy-text", "navy-900"], ["navy-muted", "navy-900"], ["navy-text", "navy-700"], ["hypo-text", "hypo-fill"],
] as const;
const MARK_PAIRS = [["mark", "panel"], ["focus", "panel"], ["mark", "off-bg"], ["z-up", "panel"], ["z-down", "panel"]] as const;

describe("themes", () => {
  it.each(["light", "dark", "high-contrast"] as const)("%s tokens meet the contrast minimums", (name) => {
    const get = theme(name);
    const min = name === "high-contrast" ? 7 : 4.5;
    for (const [fg, bg] of TEXT_PAIRS)
      expect({ pair: `${fg} on ${bg}`, ok: contrastRatio(get(fg), get(bg)) >= min }).toEqual({ pair: `${fg} on ${bg}`, ok: true });
    for (const [fg, bg] of MARK_PAIRS)
      expect({ pair: `${fg} on ${bg}`, ok: contrastRatio(get(fg), get(bg)) >= 3 }).toEqual({ pair: `${fg} on ${bg}`, ok: true });
  });

  it("keeps the navy navigation in every theme", () => {
    for (const name of ["dark", "high-contrast"] as const) expect(tokens(`:root[data-theme="${name}"]`)["navy-900"]).toBeUndefined();
  });

  it("computes WCAG contrast", () => {
    expect(contrastRatio("#000000", "#ffffff")).toBeCloseTo(21, 5);
    expect(contrastRatio("#777777", "#ffffff")).toBeCloseTo(4.48, 2);
  });

  it("follows prefers-color-scheme and prefers-contrast for the system theme", () => {
    const media = (q: Record<string, boolean>) => vi.fn((query: string) => ({ matches: q[query] ?? false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    vi.stubGlobal("matchMedia", media({ "(prefers-color-scheme: dark)": true }));
    expect(resolveTheme("system")).toBe("dark");
    applyTheme("system");
    expect(document.documentElement.dataset.theme).toBe("dark");
    vi.stubGlobal("matchMedia", media({ "(prefers-contrast: more)": true, "(prefers-color-scheme: dark)": true }));
    expect(resolveTheme("system")).toBe("high-contrast");
    applyTheme("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(readPref("argus.theme")).toBe("light");
  });

  it("applies the account's theme and saves a new choice", async () => {
    let saved: unknown = null;
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws({ theme: "dark" }) },
              "PUT /workspace/preferences": (init) => { saved = JSON.parse(String(init!.body)); return { body: ws({ theme: "high_contrast" }) }; } });
    renderAt("/");
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("dark"));
    await userEvent.selectOptions(screen.getByLabelText("Theme"), "high_contrast");
    expect(document.documentElement.dataset.theme).toBe("high-contrast");
    await waitFor(() => expect(saved).toMatchObject({ theme: "high_contrast" }));
  });
});

// --- saved views --------------------------------------------------------------------------------------------

describe("saved views", () => {
  const QUEUE = { total: 0, production_enabled: false, groups: [] };
  const VIEW = { view_id: "view-1", name: "view-name-1", list: "alerts" as const, filters: { case_id: "case-1", status: "open" }, created_at: "2026-01-01T00:00:00Z" };

  it("reapplies the last view on reopening only after the server recheck, without removed ids", async () => {
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    const fetch = stubApi({
      "/modules": { body: modulesResponse([core, alertsMod]) },
      "/workspace": { body: ws({ views: [VIEW], active_views: { alerts: "view-1" } }) },
      "/cases": { body: [] },
      "/alerts": { body: QUEUE },
      "/alerts?status=open": { body: QUEUE },
      "POST /workspace/views/view-1/restore": () => ({ body: { view_id: "view-1", name: "view-name-1", list: "alerts",
        filters: { case_id: null, job_id: null, status: "open", state: null, assignee: null, mode: null, text: null },
        removed: [{ field: "case_id", reason: "not_accessible" }] } }),
    });
    // hold the restore answer to show nothing is applied before it
    const original = fetch.getMockImplementation()!;
    fetch.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/restore")) await gate;
      return original(input, init);
    });
    renderAt("/alerts");
    expect(await screen.findByText(/Rechecking access before restoring your last view/)).toBeTruthy();
    expect(paths(fetch).filter((p) => p.startsWith("GET /alerts?"))).toEqual([]);
    release();
    expect(await screen.findByText(/Applied saved view “view-name-1” after rechecking access\. The case filter was removed: you no longer have access to it\./)).toBeTruthy();
    await waitFor(() => expect(paths(fetch)).toContain("GET /alerts?status=open"));
    const all = paths(fetch);
    expect(all.indexOf("GET /alerts?status=open")).toBeGreaterThan(all.indexOf("POST /workspace/views/view-1/restore"));
    expect(all.some((p) => p.includes("case_id=case-1"))).toBe(false); // the removed case is never queried
    expect((screen.getByLabelText("Status") as HTMLSelectElement).value).toBe("open");
    expect((screen.getByLabelText("Case") as HTMLSelectElement).value).toBe("");
  });

  it("saves the current filters as ids and values and applies a chosen view through the server", async () => {
    const V2 = { ...VIEW, view_id: "view-2", name: "view-name-2", filters: { mode: "test" as const } };
    let created: unknown = null;
    const fetch = stubApi({
      "/modules": { body: modulesResponse([core, alertsMod]) },
      "/workspace": { body: ws() },
      "/cases": { body: [CASE] },
      "/alerts": { body: QUEUE },
      "/alerts?mode=test": { body: QUEUE },
      "/alerts?case_id=case-1&status=open": { body: QUEUE },
      "PUT /workspace/preferences": { body: ws({ views: [V2], active_views: { alerts: "view-2" } }) },
      "POST /workspace/views": (init) => { created = JSON.parse(String(init!.body)); return { status: 201, body: V2 }; },
      "POST /workspace/views/view-2/restore": { body: { view_id: "view-2", name: "view-name-2", list: "alerts",
        filters: { case_id: "case-1", status: "open" }, removed: [] } },
    });
    renderAt("/alerts");
    const user = userEvent.setup();
    await user.selectOptions(await screen.findByLabelText("Mode"), "test");
    await user.type(screen.getByLabelText("Save current filters as"), "view-name-2");
    await user.click(screen.getByRole("button", { name: "Save view" }));
    await waitFor(() => expect(created).toEqual({ name: "view-name-2", list: "alerts", filters: { mode: "test" } }));
    // the restore answer, not the stored copy, decides the filters
    await user.selectOptions(screen.getByLabelText("Saved view"), "view-2");
    await user.click(screen.getByRole("button", { name: "Apply view" }));
    await waitFor(() => expect(paths(fetch)).toContain("GET /alerts?case_id=case-1&status=open"));
    expect((screen.getByLabelText("Mode") as HTMLSelectElement).value).toBe("");
  });

  it("filters the investigations list by a restored view", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/workspace": { body: ws({ views: [{ ...VIEW, list: "investigations", filters: { state: "paused" } }], active_views: { investigations: "view-1" } }) },
      "/investigations": { body: [run("job-1", "running"), run("job-2", "paused")] },
      "/cases": { body: [CASE] },
      "POST /workspace/views/view-1/restore": { body: { view_id: "view-1", name: "view-name-1", list: "investigations", filters: { state: "paused" }, removed: [] } },
    });
    renderAt("/investigations");
    await screen.findByText(/Applied saved view/);
    const rows = within(screen.getByRole("table")).getAllByRole("row");
    expect(rows).toHaveLength(2);
    expect(rows[1]!.textContent).toContain("Paused");
  });
});

// --- bookmarks ----------------------------------------------------------------------------------------------

describe("bookmarks", () => {
  const BM = { bookmark_id: "bm-1", kind: "finding" as const, target_id: "fnd-1", label: "label-1", subject_ref: null, start: null, end: null, created_at: "2026-01-01T00:00:00Z" };

  it("says a bookmark is no longer accessible when the server's recheck refuses it", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws({ layout: ["bookmarks"], bookmarks: [BM] }) },
              "POST /workspace/bookmarks/bm-1/open": { status: 404, body: { code: "not_found", message: "not found" } } });
    renderAt("/");
    await userEvent.click(await screen.findByRole("button", { name: "label-1" }));
    expect((await screen.findByText(/No longer accessible/)).getAttribute("role")).toBe("status");
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeTruthy(); // nothing opened
  });

  it("opens an accessible bookmark after the check", async () => {
    const fetch = stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws({ layout: ["bookmarks"], bookmarks: [BM] }) },
                            "POST /workspace/bookmarks/bm-1/open": { body: BM }, "/findings/fnd-1/versions": { body: [] } });
    renderAt("/");
    await userEvent.click(await screen.findByRole("button", { name: "label-1" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Finding" })).toBeTruthy();
    const all = paths(fetch);
    expect(all.indexOf("POST /workspace/bookmarks/bm-1/open")).toBeLessThan(all.indexOf("GET /findings/fnd-1/versions"));
  });

  it("bookmarks an investigation by id", async () => {
    let body: unknown = null;
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws() }, "/investigations/job-1": { body: run("job-1", "complete") },
              "/investigations/job-1/progress": { body: { job_id: "job-1", state: "complete", test: true, windows_committed: 1, windows_total: 2, usage: {}, error_code: null, cancel_requested: false, reason: null } },
              "POST /workspace/bookmarks": (init) => { body = JSON.parse(String(init!.body)); return { status: 201, body: { ...BM, kind: "investigation", target_id: "job-1" } }; } });
    renderAt("/investigations/job-1");
    await userEvent.click(await screen.findByRole("button", { name: "Bookmark this investigation" }));
    await waitFor(() => expect(body).toEqual({ kind: "investigation", target_id: "job-1", label: "subj-a · src-1" }));
    expect(await screen.findByRole("button", { name: "Bookmarked: remove this investigation" })).toBeTruthy();
  });
});

// --- linked windows -----------------------------------------------------------------------------------------

class FakeChannel {
  static all: FakeChannel[] = [];
  posted: unknown[] = [];
  onmessage: ((ev: MessageEvent) => void) | null = null;
  constructor(readonly name: string) { FakeChannel.all.push(this); }
  postMessage(m: unknown) { this.posted.push(structuredClone(m)); }
  close() {}
  deliver(data: unknown) { this.onmessage?.({ data } as MessageEvent); }
}

describe("linked windows", () => {
  it("sanitizes messages to ids and times", () => {
    expect(sanitizeLink({ type: "open", job_id: "job-1", events: [{ raw: "x" }] })).toEqual({ type: "open", job_id: "job-1" });
    expect(sanitizeLink({ type: "view", job_id: "job-1", subject: "subj-a", start: 1, end: 2, cursor: null, payload: "x" }))
      .toEqual({ type: "view", job_id: "job-1", subject: "subj-a", start: 1, end: 2, cursor: null });
    expect(sanitizeLink({ type: "view", job_id: "job-1", subject: "subj-a", start: 2, end: 1, cursor: null })).toBeNull();
    expect(sanitizeLink({ type: "open", job_id: "../x y" })).toBeNull();
    expect(sanitizeLink("job-1")).toBeNull();
  });

  it("posts only ids and times and follows the partner's investigation", async () => {
    FakeChannel.all = [];
    vi.stubGlobal("BroadcastChannel", FakeChannel);
    const open = vi.fn();
    vi.stubGlobal("open", open);
    const fetch = stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws() },
                            "/investigations/job-1": { body: run("job-1", "complete") }, "/investigations/job-2": { body: run("job-2", "complete") } });
    renderAt("/investigations/job-1");
    await userEvent.click(await screen.findByRole("button", { name: "Open linked window" }));
    const token = linkToken()!;
    expect(open).toHaveBeenCalledWith(`/investigations/job-1?link=${token}`, "_blank", "noopener");
    const ch = FakeChannel.all.at(-1)!;
    expect(ch.name).toBe(`argus.link.${token}`);
    await waitFor(() => expect(ch.posted).toContainEqual({ type: "open", job_id: "job-1" }));
    postLink({ type: "view", job_id: "job-1", subject: "subj-a", start: 1, end: 2, cursor: 1, events: [{ raw: "x" }] } as never);
    for (const m of ch.posted) expect(Object.keys(m as object).every((k) => ["type", "job_id", "subject", "start", "end", "cursor"].includes(k))).toBe(true);

    ch.deliver({ type: "open", job_id: "job-2", payload: { raw: "x" } });
    await waitFor(() => expect(paths(fetch)).toContain("GET /investigations/job-2"));
    await waitFor(() => expect(ch.posted).toContainEqual({ type: "open", job_id: "job-2" }));
  });

  it("joins a link from the URL of a linked tab", async () => {
    vi.stubGlobal("BroadcastChannel", FakeChannel);
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws() }, "/investigations/job-1": { body: run("job-1", "complete") } });
    renderAt(`/investigations/job-1?link=${"a".repeat(32)}`);
    await screen.findByRole("heading", { level: 1, name: "Investigation" });
    expect(linkToken()).toBe("a".repeat(32));
    expect(await screen.findByText("Linked")).toBeTruthy();
  });
});

// --- browser storage ----------------------------------------------------------------------------------------

describe("browser storage policy", () => {
  it("removes every key outside the allowlist, and allowlisted keys holding anything else", () => {
    localStorage.setItem("argus.events.cache", JSON.stringify([{ timestamp: "2026-01-01T00:00:00Z", action: "act-1", resource: "res-1" }]));
    localStorage.setItem("argus.nav.collapsed", JSON.stringify({ events: [{ raw: "x" }] }));
    localStorage.setItem("argus.theme", "dark");
    localStorage.setItem("argus.newInvestigation.mode", "guided");
    sessionStorage.setItem("argus.lastPage", JSON.stringify({ events: [] }));
    const removed = enforceStoragePolicy();
    expect(removed.sort()).toEqual(["argus.events.cache", "argus.lastPage", "argus.nav.collapsed"]);
    expect({ ...localStorage }).toEqual({ "argus.theme": "dark", "argus.newInvestigation.mode": "guided" });
    expect(sessionStorage.length).toBe(0);
  });

  it("purges seeded payloads when the app starts", async () => {
    localStorage.setItem("events", "[{\"raw\":\"x\"}]");
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/workspace": { body: ws() } });
    renderAt("/");
    await screen.findByRole("navigation", { name: "Primary" });
    expect(localStorage.getItem("events")).toBeNull();
  });

  it("refuses to write anything but an allowlisted preference", () => {
    expect(writePref("argus.theme", "dark")).toBe(true);
    expect(writePref("argus.theme", "{\"raw\":\"x\"}")).toBe(false);
    expect(writePref("argus.events" as never, "x")).toBe(false);
    expect(localStorage.getItem("argus.events")).toBeNull();
    expect(STORAGE_ALLOWLIST).toEqual(["argus.nav.collapsed", "argus.newInvestigation.mode", "argus.theme"]);
  });

  it("writes only allowlisted preferences across the dashboard, alerts, saved views, bookmarks and investigation flows", async () => {
    const writes: [string, string][] = [];
    const real = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, k: string, v: string) {
      writes.push([k, v]);
      real.call(this, k, v);
    });
    const user = userEvent.setup();
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod, alertsMod]) },
      "/workspace": { body: ws({ bookmarks: [{ bookmark_id: "bm-1", kind: "investigation", target_id: "job-1", label: "label-1", subject_ref: null, start: null, end: null, created_at: "2026-01-01T00:00:00Z" }] }) },
      "/investigations": { body: [run("job-1", "running")] },
      "/investigations/job-1": { body: run("job-1", "running") },
      "/investigations/job-1/events?limit=50": { body: { job_id: "job-1", state: "available", reason: null, source_id: "src-1", interval: { start: "2026-01-01T00:00:00Z", end: "2026-01-03T00:00:00Z" },
        next_cursor: null, truncated: false, returned: 1, matched_total: null, withheld: 0, warnings: [],
        events: [{ timestamp: "2026-01-01T01:00:00Z", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a", action: "act-1", resource: "res-1", outcome: null,
                   device_ref: null, process_name: null, mapping_version: "1", link: { source_id: "src-1", source_event_id: "ev-1", raw_locator: "row:1", url: null } }] } },
      "/alerts": { body: { total: 0, production_enabled: false, groups: [] } },
      "/cases": { body: [CASE] },
      "/cases/case-1/findings": { body: [] },
      "/sources/status": { body: [] },
      "POST /workspace/bookmarks/bm-1/open": { body: { bookmark_id: "bm-1", kind: "investigation", target_id: "job-1", label: "label-1", subject_ref: null, start: null, end: null, created_at: "2026-01-01T00:00:00Z" } },
    });
    const view = render(<MemoryRouter initialEntries={["/"]}><App /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: "label-1" }));
    await screen.findByRole("heading", { level: 1, name: "Investigation" });
    await user.click(await screen.findByRole("tab", { name: "Events" }));
    expect(await screen.findByText("act-1")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Collapse navigation" }));
    await user.selectOptions(screen.getByLabelText("Theme"), "dark");
    view.unmount();
    expect(writes.length).toBeGreaterThan(0);
    for (const [k, v] of writes) expect({ k, ok: isAllowedEntry(k, v) }).toEqual({ k, ok: true });
    expect(JSON.stringify(writes)).not.toMatch(/act-1|res-1|row:1|subj-a|job-1/);
  });
});
