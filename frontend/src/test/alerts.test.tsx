// 15A: alert queue grouped by subject, day and rule (expands to alerts, then evidence), review controls, bulk
// actions with partial failures, and "Raise alert" from a finding. Structural, API-shaped fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Alert, AlertQueue } from "../api/alerts";
import type { FindingView } from "../api/analysis";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const alertsMod = mod("alerts", { ui_routes: ["/alerts"], analyses: ["manual alerts"], provides: ["alerts.manual"] });
const REF = { source_id: "src-1", source_event_id: null, raw_locator: "row:2" };
const REF3 = { source_id: "src-1", source_event_id: null, raw_locator: "row:3" };

function alert(id: string, over: Partial<Alert> = {}): Alert {
  return {
    alert_id: id, case_id: "case-1", job_id: "job-1", finding_id: null, finding_version: null, origin: "manual", rule_ref: null,
    author: "user-1", author_name: "user-a", reason: `reason-${id}`, subject_ref: "subj-a",
    period: { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" }, day: "2026-01-04", evidence: [REF, REF3],
    mode: "test", status: "draft", assignee: null, assignee_name: null, created_at: "2026-01-06T00:00:00Z",
    updated_at: "2026-01-06T00:00:00Z", notes: [], ...over,
  };
}

const QUEUE: AlertQueue = {
  total: 3, production_enabled: false, groups: [
    { subject_ref: "subj-a", day: "2026-01-06", rule: "manual", count: 1, by_status: { draft: 1 },
      alerts: [alert("alr-3", { day: "2026-01-06" })] },
    { subject_ref: "subj-a", day: "2026-01-04", rule: "manual", count: 2, by_status: { draft: 1, in_review: 1 },
      alerts: [alert("alr-1"), alert("alr-2", { status: "in_review", assignee: "user-r", assignee_name: "rev-1",
        notes: [{ note_id: 1, author: "user-r", author_name: "rev-1", text: "note-1", created_at: "2026-01-07T00:00:00Z" }] })] },
  ],
};

const reviewer = { user_id: "user-r", username: "rev-1", roles: ["alert_reviewer", "analyst"] };
const analystOnly = { user_id: "user-a", username: "user-a", roles: ["analyst"] };

/** Signed in as an analyst who is also an alert reviewer (a permitted combination, D-013) unless overridden. */
function stubQueue(extra: Record<string, unknown> = {}) {
  return stubApi({
    "/auth/me": { body: reviewer },
    "/modules": { body: modulesResponse([core, alertsMod]) },
    "/cases": { body: [{ case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z" }] },
    "/alerts": { body: QUEUE },
    "/cases/case-1/alert-reviewers": { body: [{ user_id: "user-r", username: "rev-1" }] },
    "/alerts/alr-2/evidence": { body: { alert_id: "alr-2", job_id: "job-1", total: 2, offset: 0, items: [
      { ref: REF, status: "found", reason: null, link: { ...REF, url: null },
        event: { timestamp: "2026-01-04T09:00:00Z", subject_ref: "subj-a", action: "act-1", resource: "res-1", outcome: null, link: { ...REF, url: null } } },
      { ref: REF3, status: "expired", reason: "run_data_expired", link: null, event: null }] } },
    ...extra,
  } as Parameters<typeof stubApi>[0]);
}

describe("alert queue", () => {
  it("groups by subject, day and rule with counts and expands to alerts and their evidence", async () => {
    stubQueue();
    renderAt("/alerts");
    const table = await screen.findByRole("table");
    expect(screen.getByText(/Production alerts are off for this deployment/)).toBeTruthy();
    const groups = table.querySelectorAll("tbody.alert-group");
    expect(groups).toHaveLength(2);
    const second = within(groups[1] as HTMLElement);
    expect(second.getByText("2", { selector: "td.num" })).toBeTruthy();
    expect(second.getByText("Draft (local): 1")).toBeTruthy();
    expect(second.getByText("In review: 1")).toBeTruthy();
    expect(table.querySelectorAll("tr.alert-row")).toHaveLength(0);

    const show = second.getByRole("button", { name: "Show 2026-01-04" });
    await userEvent.click(show);
    expect(show.getAttribute("aria-expanded")).toBe("true");
    expect(second.getByText("reason-alr-1")).toBeTruthy();
    expect(second.getAllByText("Test, local only")).toHaveLength(2);

    const row = (groups[1] as HTMLElement).querySelector('[data-alert-id="alr-2"]') as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Details" }));
    const ev = await screen.findByRole("list", { name: "Alert evidence" });
    expect(within(ev).getByText("Found at the source")).toBeTruthy();
    expect(within(ev).getByText("Expired")).toBeTruthy();
    expect(within(ev).getByText("run_data_expired")).toBeTruthy();
    expect(within(screen.getByRole("list", { name: "Notes" })).getByText("note-1")).toBeTruthy();
    // Only allowed transitions are offered.
    const move = screen.getByLabelText("Move to") as HTMLSelectElement;
    expect([...move.options].map((o) => o.value)).toEqual(["", "closed_valid", "closed_benign", "closed_insufficient_evidence"]);
  });

  it("changes status and adds a note on one alert, then reloads", async () => {
    const posts: { path: string; body: unknown }[] = [];
    const record = (path: string) => (init?: RequestInit) => {
      posts.push({ path, body: JSON.parse(String(init?.body)) });
      return { body: alert("alr-2") };
    };
    const fetch = stubQueue({ "POST /alerts/alr-2/status": record("status"), "POST /alerts/alr-2/notes": record("notes") });
    renderAt("/alerts");
    const table = await screen.findByRole("table");
    await userEvent.click(within(table).getByRole("button", { name: "Show 2026-01-04" }));
    const row = table.querySelector('[data-alert-id="alr-2"]') as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Details" }));
    await userEvent.selectOptions(await screen.findByLabelText("Move to"), "closed_benign");
    await userEvent.type(screen.getByLabelText("Add note"), "note-2");
    await userEvent.click(screen.getByRole("button", { name: "Add note" }));
    await screen.findByRole("table");
    expect(posts).toEqual([{ path: "status", body: { status: "closed_benign" } }, { path: "notes", body: { text: "note-2" } }]);
    expect(fetch.mock.calls.filter(([url]) => String(url) === "/api/v1/alerts").length).toBeGreaterThanOrEqual(3);
  });

  it("applies bulk actions to the selected alerts and lists each refusal", async () => {
    let sent: unknown = null;
    stubQueue({
      "POST /alerts/bulk": (init?: RequestInit) => {
        sent = JSON.parse(String(init?.body));
        return { body: { action: "status", succeeded: 1, failed: 1, results: [
          { alert_id: "alr-1", ok: true, code: null }, { alert_id: "alr-2", ok: false, code: "invalid_transition" }] } };
      },
    });
    renderAt("/alerts");
    await screen.findByRole("table");
    expect(screen.getByText(/Select alerts to assign/)).toBeTruthy();
    await userEvent.click(screen.getByRole("checkbox", { name: /Select all 2 alerts of subj-a on 2026-01-04/ }));
    const bar = screen.getByRole("form", { name: "Bulk actions" });
    expect(within(bar).getByText("2 selected")).toBeTruthy();
    const apply = within(bar).getByRole("button", { name: "Apply" }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true); // no status chosen yet
    await userEvent.selectOptions(within(bar).getByLabelText("New status"), "in_review");
    await userEvent.click(apply);
    const status = await within(bar).findByText(/Applied to 1 of 2/);
    expect(within(status.closest("[role=status]") as HTMLElement).getByText("invalid_transition")).toBeTruthy();
    expect(sent).toEqual({ alert_ids: ["alr-1", "alr-2"], action: "status", status: "in_review" });
  });

  it("offers the case filter to a reviewer-only account without reading the case list (browser e2e finding)", async () => {
    const fn = stubQueue({ "/auth/me": { body: { user_id: "user-r", username: "rev-1", roles: ["alert_reviewer"] } },
                           "/cases": { status: 403, body: { code: "forbidden", message: "forbidden" } } });
    renderAt("/alerts");
    await screen.findByRole("table");
    const filter = within(screen.getByRole("form", { name: "Alert filters" })).getByLabelText("Case");
    expect(await within(filter).findByRole("option", { name: "case-1" })).toBeTruthy();
    expect(fn.mock.calls.some(([u]) => String(u).endsWith("/api/v1/cases"))).toBe(false);
  });

  it("offers a reviewer-only account no links to the finding or investigation it cannot open (browser e2e finding)", async () => {
    stubQueue({ "/auth/me": { body: { user_id: "user-r", username: "rev-1", roles: ["alert_reviewer"] } },
                "/alerts": { body: { ...QUEUE, groups: [{ ...QUEUE.groups[1]!, alerts: [alert("alr-2", { finding_id: "fnd-1", finding_version: 2 })] }] } },
                "/alerts/alr-2/evidence": { body: { alert_id: "alr-2", job_id: "job-1", total: 0, offset: 0, items: [] } } });
    renderAt("/alerts");
    await userEvent.click(await screen.findByRole("button", { name: /Show 2026-01-04/ }));
    await userEvent.click(screen.getByRole("button", { name: "Details" }));
    const detail = await screen.findByRole("region", { name: "Alert alr-2" });
    expect(within(detail).getByText(/Finding fnd-1, version 2/)).toBeTruthy();
    expect(within(detail).queryByRole("link", { name: /Finding fnd-1/ })).toBeNull();
    expect(within(detail).queryByRole("link", { name: /open the investigation/ })).toBeNull();
  });

  it("hides review controls from an analyst without the alert reviewer role", async () => {
    stubQueue({ "/auth/me": { body: analystOnly } });
    renderAt("/alerts");
    const table = await screen.findByRole("table");
    await userEvent.click(within(table).getByRole("button", { name: "Show 2026-01-04" }));
    const row = table.querySelector('[data-alert-id="alr-2"]') as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Details" }));
    await screen.findByRole("list", { name: "Alert evidence" });
    const detail = within(screen.getByRole("region", { name: "Alert alr-2" }));
    expect(detail.queryByLabelText("Move to")).toBeNull();
    expect(detail.queryByLabelText("Assignee")).toBeNull();
    expect(screen.getByLabelText("Add note")).toBeTruthy(); // analysts may add notes
    await userEvent.click(screen.getByRole("checkbox", { name: /Select all 2 alerts of subj-a on 2026-01-04/ }));
    const bar = screen.getByRole("form", { name: "Bulk actions" });
    expect([...(within(bar).getByLabelText("Action") as HTMLSelectElement).options].map((o) => o.value)).toEqual(["note"]);
  });

  it("states the empty queue and how alerts are raised", async () => {
    stubQueue({ "/alerts": { body: { total: 0, production_enabled: false, groups: [] } } });
    renderAt("/alerts");
    expect(await screen.findByRole("heading", { name: "No alerts in your cases" })).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });
});

describe("raise alert from a finding", () => {
  const finding = {
    finding: { finding_id: "fnd-1", version: 2, run_id: "run-1", subject_ref: "subj-a", period: { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" },
               claims: [], event_refs: [REF], comparison: null, uncertainty: "unc-1", contrary_evidence: [], missing_evidence: [],
               disposition: { state: "pending", analyst: null, decided_at: null, reason: null }, model_provenance: null,
               severity: null, evidence_confidence: null, novelty: null },
    case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: {} as FindingView["basis"], review_state: "not_requested",
    created_by: "user-1", created_at: "2026-01-06T00:00:00Z", expires_at: null, latest_version: 2, publishable: false,
    publication_block: "discovery_only",
  } as FindingView;
  const findingApi = {
    "/findings/fnd-1/versions": { body: [finding] },
    "/findings/fnd-1/evidence": { body: { finding_id: "fnd-1", version: 2, job_id: "job-1", total: 0, offset: 0, items: [] } },
  };

  it("needs a reason, keeps test mode by default and offers production only when authorized", async () => {
    let sent: unknown = null;
    stubApi({
      "/auth/me": { body: analystOnly },
      "/modules": { body: modulesResponse([core, alertsMod]) },
      ...findingApi,
      "/alerts/publication": { body: { production_enabled: false } },
      "POST /alerts": (init?: RequestInit) => {
        sent = JSON.parse(String(init?.body));
        return { status: 201, body: alert("alr-9", { finding_id: "fnd-1", finding_version: 2 }) };
      },
    });
    renderAt("/findings/fnd-1");
    await userEvent.click(await screen.findByRole("button", { name: "Raise alert" }));
    const form = screen.getByRole("form", { name: /Raise alert: finding version 2/ });
    await userEvent.click(within(form).getByRole("button", { name: "Raise alert" }));
    expect(within(form).getByText("Give the reason for raising this alert.")).toBeTruthy();
    expect(sent).toBeNull();
    const production = within(form).getByRole("radio", { name: "Production" }) as HTMLInputElement;
    expect(production.disabled).toBe(true);
    expect(within(form).getByText(/off for this deployment until the owner authorizes/)).toBeTruthy();
    expect((within(form).getByRole("radio", { name: /Test: local draft/ }) as HTMLInputElement).checked).toBe(true);
    await userEvent.type(within(form).getByLabelText("Reason (required)"), "reason-9");
    await userEvent.click(within(form).getByRole("button", { name: "Raise alert" }));
    expect(await screen.findByText(/saved as a local test draft; nothing was sent anywhere/)).toBeTruthy();
    expect(sent).toEqual({ reason: "reason-9", mode: "test", finding_id: "fnd-1", finding_version: 2 });
  });

  it("is not offered to a role that cannot raise alerts", async () => {
    stubApi({ "/auth/me": { body: { user_id: "user-r", username: "rev-1", roles: ["alert_reviewer"] } },
              "/modules": { body: modulesResponse([core, alertsMod]) }, ...findingApi, "/alerts/publication": { body: { production_enabled: false } } });
    renderAt("/findings/fnd-1");
    await screen.findByRole("heading", { level: 1, name: "Finding" });
    await screen.findByText("unc-1");
    expect(screen.queryByRole("button", { name: "Raise alert" })).toBeNull();
  });

  it("is not offered when the alerts module is unavailable", async () => {
    stubApi({ "/modules": { body: modulesResponse([core, mod("alerts", { status: "disabled", ui_routes: ["/alerts"] })]) }, ...findingApi });
    renderAt("/findings/fnd-1");
    expect(await screen.findByText("Evidence status")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Raise alert" })).toBeNull();
  });
});
