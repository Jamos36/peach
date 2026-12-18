// 17A: case list, case detail (owner, members, outcome and reopening, append-only notes), evidence references in
// their three states (live, preserved, unresolved), integrity verification and the approver's preservation queue.
// Structural, API-shaped fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { CaseDetail, CaseReference, PreservationRequest, RetainedEvidence } from "../api/cases";
import { core, modulesResponse, renderAt, stubApi } from "./fixtures";

const ME = { user_id: "user-1", username: "user-a", roles: ["analyst"] };
const REF2 = { source_id: "src-1", source_event_id: null, raw_locator: "row:2" };
const REF3 = { source_id: "src-1", source_event_id: null, raw_locator: "row:3" };
const REF4 = { source_id: "src-1", source_event_id: null, raw_locator: "row:4" };
const SHA = "a".repeat(64);

function detail(over: Partial<CaseDetail> = {}): CaseDetail {
  return {
    case_id: "case-1", title: "case-title-1", owner_id: "user-1", owner_name: "user-a", created_at: "2026-01-01T00:00:00Z",
    outcome: "open", outcome_note: null, outcome_at: null,
    members: [{ user_id: "user-1", username: "user-a", roles: ["analyst"], owner: true },
              { user_id: "user-2", username: "user-b", roles: ["analyst"], owner: false }],
    history: [{ at: "2026-01-01T00:00:00Z", actor: "user-1", actor_name: "user-a", kind: "created", subject_user: null, subject_name: null, detail: null }],
    notes: [{ note_id: 1, author: "user-1", author_name: "user-a", text: "note-1", corrects: null, created_at: "2026-01-02T00:00:00Z" }],
    ...over,
  };
}

const ref = (r: typeof REF2, over: Partial<CaseReference>): CaseReference => ({
  job_id: "job-1", ref: r, cited_by: { findings: ["fnd-1"], alerts: [] }, state: "live", reason: null, live_until: null,
  preserved: null, pending_request: null, link: null, event: null, ...over,
});

const REFS = {
  case_id: "case-1", total: 3, offset: 0, items: [
    ref(REF2, { state: "preserved", preserved: { evidence_id: "ret-1", sha256: SHA, retained_at: "2026-01-05T00:00:00Z", expires_at: null } }),
    ref(REF3, { state: "unresolved", reason: "run_data_expired" }),
    ref(REF4, { state: "live", event: { timestamp: "2026-01-04T09:00:00Z", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a",
      action: "act-1", resource: "res-1", outcome: null, device_ref: null, process_name: null, mapping_version: "map-1:1", link: { ...REF4, url: null } } }),
  ],
};

const KEPT: RetainedEvidence = {
  evidence_id: "ret-1", case_id: "case-1", kind: "excerpt/1", sha256: SHA, retained_by: "user-1", retained_by_name: "user-a",
  authorized_by: "user-9", authorized_by_name: "approver-1", request_id: "prq-1", reason: "reason-p", retained_at: "2026-01-05T00:00:00Z",
  expires_at: null, body: { kind: "excerpt/1", ref: REF2, mapping_version: "map-1:1", fields: { action: "act-1", resource: "res-1", outcome: null } },
  integrity: { evidence_id: "ret-1", stored_sha256: SHA, computed_sha256: SHA, canonical: true, intact: true },
};

const REQ: PreservationRequest = {
  request_id: "prq-2", case_id: "case-1", job_id: "job-1", ref: REF4, finding_id: "fnd-1", alert_id: null, reason: "reason-q",
  requested_by: "user-2", requested_by_name: "user-b", requested_at: "2026-01-06T00:00:00Z", state: "pending", decided_by: null,
  decided_by_name: null, decided_at: null, decision_note: null, failure_code: null, evidence_id: null,
};

function stubCase(extra: Record<string, unknown> = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core]) },
    "/auth/me": { body: ME },
    "/cases/case-1": { body: detail() },
    "/cases/case-1/findings": { body: [] },
    "/cases/case-1/alerts": { body: [] },
    "/cases/case-1/member-candidates": { body: [{ user_id: "user-3", username: "rev-1", roles: ["alert_reviewer"] }] },
    "/cases/case-1/references?offset=0&limit=20": { body: REFS },
    "/cases/case-1/preserved": { body: [KEPT] },
    "/cases/case-1/preservation-requests": { body: [] },
    "/cases/case-1/reports": { body: [] },
    ...extra,
  } as Parameters<typeof stubApi>[0]);
}

describe("cases", () => {
  it("lists the user's cases with their outcome", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/auth/me": { body: ME }, "/cases": { body: [
      { case_id: "case-1", title: "case-title-1", owner_id: "user-1", created_at: "2026-01-01T00:00:00Z", outcome: "closed_other" }] } });
    renderAt("/cases");
    const link = await screen.findByRole("link", { name: "case-title-1" });
    expect(link.getAttribute("href")).toBe("/cases/case-1");
    expect(screen.getByText("Closed: other")).toBeTruthy();
  });

  it("shows owner, members, notes and the three reference states distinctly", async () => {
    stubCase();
    renderAt("/cases/case-1");
    const refs = await screen.findByRole("list", { name: "Evidence references" });
    const items = refs.querySelectorAll("li");
    expect([...items].map((li) => li.getAttribute("data-reference-state"))).toEqual(["preserved", "unresolved", "live"]);
    expect(within(items[0] as HTMLElement).getByText("Preserved excerpt")).toBeTruthy();
    expect(within(items[1] as HTMLElement).getByText("Unresolved reference")).toBeTruthy();
    expect(within(items[1] as HTMLElement).getByText("run_data_expired")).toBeTruthy();
    expect(within(items[1] as HTMLElement).queryByRole("button", { name: "Request preservation" })).toBeNull();
    expect(within(items[2] as HTMLElement).getByText("Live at source")).toBeTruthy();
    expect(within(items[2] as HTMLElement).getByRole("button", { name: "Request preservation" })).toBeTruthy();
    const members = screen.getByRole("list", { name: "Members" });
    expect(within(members).getByRole("button", { name: "Remove user-b" })).toBeTruthy();
    expect(within(screen.getByRole("list", { name: "Case notes" })).getByText(/note-1/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Edit|Delete/ })).toBeNull();
    const kept = await screen.findByRole("list", { name: "Preserved evidence" });
    expect(within(kept).getByText("Integrity verified")).toBeTruthy();
    expect(within(kept).getAllByText(SHA).length).toBeGreaterThan(0);
  });

  it("verifies a preserved excerpt again and shows a mismatch", async () => {
    stubCase({ "POST /evidence/ret-1/verify": { body: { evidence_id: "ret-1", stored_sha256: SHA, computed_sha256: "b".repeat(64), canonical: true, intact: false } } });
    renderAt("/cases/case-1");
    const kept = await screen.findByRole("list", { name: "Preserved evidence" });
    await userEvent.click(within(kept).getByRole("button", { name: "Verify again" }));
    expect(await within(kept).findByText("Integrity mismatch")).toBeTruthy();
    expect(within(kept).getByText("b".repeat(64))).toBeTruthy();
  });

  it("requests preservation of a live reference with a reason", async () => {
    let sent: unknown = null;
    stubCase({ "POST /cases/case-1/preservation-requests": (init?: RequestInit) => {
      sent = JSON.parse(String(init?.body));
      return { status: 201, body: { ...REQ, requested_by: "user-1" } };
    } });
    renderAt("/cases/case-1");
    const refs = await screen.findByRole("list", { name: "Evidence references" });
    await userEvent.click(within(refs).getByRole("button", { name: "Request preservation" }));
    await userEvent.type(within(refs).getByLabelText("Reason to preserve"), "reason-q");
    await userEvent.click(within(refs).getByRole("button", { name: "Send request" }));
    expect(sent).toEqual({ job_id: "job-1", ref: REF4, reason: "reason-q" });
  });

  it("closes with closed_other only with a note, and reopens with a reason", async () => {
    let body: unknown = null;
    stubCase({ "POST /cases/case-1/outcome": (init?: RequestInit) => {
      body = JSON.parse(String(init?.body));
      return { body: detail({ outcome: "closed_other", outcome_note: "note-c", outcome_at: "2026-01-07T00:00:00Z" }) };
    } });
    renderAt("/cases/case-1");
    const form = await screen.findByRole("form", { name: "Close case" });
    await userEvent.selectOptions(within(form).getByLabelText("Close with outcome"), "closed_other");
    const close = within(form).getByRole("button", { name: "Close case" }) as HTMLButtonElement;
    expect(close.disabled).toBe(true);
    await userEvent.type(within(form).getByLabelText("Note (required)"), "note-c");
    await userEvent.click(close);
    expect(body).toEqual({ outcome: "closed_other", note: "note-c" });
    expect(await screen.findByRole("form", { name: "Reopen case" })).toBeTruthy();
    expect(screen.getAllByText("Closed: other").length).toBeGreaterThan(0);
  });

  it("adds a correction as a new note", async () => {
    let body: unknown = null;
    stubCase({ "POST /cases/case-1/notes": (init?: RequestInit) => {
      body = JSON.parse(String(init?.body));
      return { status: 201, body: detail() };
    } });
    renderAt("/cases/case-1");
    const notes = await screen.findByRole("list", { name: "Case notes" });
    await userEvent.click(within(notes).getByRole("button", { name: "Correct" }));
    await userEvent.type(screen.getByLabelText("Correction"), "note-1b");
    await userEvent.click(screen.getByRole("button", { name: "Add correction" }));
    expect(body).toEqual({ text: "note-1b", corrects: 1 });
  });

  it("hides membership and outcome controls from a member who is not the owner", async () => {
    stubCase({ "/auth/me": { body: { ...ME, user_id: "user-2", username: "user-b" } } });
    renderAt("/cases/case-1");
    await screen.findByRole("list", { name: "Members" });
    expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull();
    expect(screen.queryByRole("form", { name: "Close case" })).toBeNull();
    expect(screen.getByText(/Only the case owner changes membership/)).toBeTruthy();
  });
});

describe("preservation queue", () => {
  it("lets an approver authorize a request and reports the result", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/auth/me": { body: { user_id: "user-9", username: "approver-1", roles: ["approver"] } },
      "/preservation-requests/pending": { body: [REQ] },
      "POST /preservation-requests/prq-2/authorize": { body: { ...REQ, state: "preserved", evidence_id: "ret-2" } },
    });
    renderAt("/preservation");
    const list = await screen.findByRole("list", { name: "Pending preservation requests" });
    expect(within(list).getByText("reason-q")).toBeTruthy();
    expect((within(list).getByRole("button", { name: "Refuse" }) as HTMLButtonElement).disabled).toBe(true);
    await userEvent.click(within(list).getByRole("button", { name: "Authorize" }));
    expect(await within(list).findByText(/Preserved\./)).toBeTruthy();
  });
});
