// 12C approver screen on the AI governance page: pending exception requests, approve and refuse with a note,
// conflicts shown inline, and the panel hidden for people who are not approvers (403).
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { AigovException } from "../api/aigov";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const aig = mod("ai_governance", { ui_routes: ["/ai-governance"] });
const MODEL = { catalog_id: "cat-b1", model: "model-b", version: "v1", sha256: null, route: null };

function exc(over: Partial<AigovException>): AigovException {
  return { exception_id: "aie-1", case_id: "case-1", job_id: "job-1", subject_id: "subj-a", model_key: "cat:cat-b1", model: MODEL,
    reference: "exc-ref-1", reason: "reason-x", effective_from: "2026-01-01T00:00:00Z", effective_to: null,
    state: "requested", status: "requested", overlaps_run: null, requested_by: "user-a", requested_at: "2026-01-12T00:00:00Z",
    decided_by: null, decided_at: null, decision_note: null, ...over };
}
const PENDING = [exc({}), exc({ exception_id: "aie-2", reference: "exc-ref-2" })];

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, aig]) },
    "/ai-governance/catalog": { body: { state: "config_unset", catalog_version: null, reference: null, entries: [] } },
    "/investigations": { body: [] },
    "GET /ai-governance/exceptions/pending": { body: PENDING },
    ...extra,
  });
}

describe("AI exception approver panel", () => {
  it("approves one request with a note and refuses another", async () => {
    const sent: Record<string, unknown> = {};
    stub({
      "POST /ai-governance/exceptions/aie-1/approve": (init) => { sent.approve = JSON.parse(String(init!.body)); return { body: exc({ state: "approved", status: "in_effect", decided_by: "approver-1" }) }; },
      "POST /ai-governance/exceptions/aie-2/refuse": (init) => { sent.refuse = JSON.parse(String(init!.body)); return { body: exc({ exception_id: "aie-2", reference: "exc-ref-2", state: "refused", status: "refused" }) }; },
    });
    renderAt("/ai-governance");
    const table = await screen.findByRole("table", { name: "Exception requests awaiting a decision" });
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    await userEvent.type(screen.getByLabelText("Decision note for exc-ref-1"), "note-1");
    await userEvent.click(screen.getByRole("button", { name: "Approve exc-ref-1" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Approve exc-ref-1" })).toBeNull());
    expect(sent.approve).toEqual({ note: "note-1" });
    await userEvent.click(screen.getByRole("button", { name: "Refuse exc-ref-2" }));
    await waitFor(() => expect(screen.getByText("No exception requests are waiting for a decision.")).toBeTruthy());
    expect(sent.refuse).toEqual({ note: null });
    const decisions = screen.getByRole("list", { name: "Decisions made" });
    expect(decisions.textContent).toContain("exc-ref-1: approved");
    expect(decisions.textContent).toContain("exc-ref-2: refused");
  });

  it("shows a conflict inline and keeps the request", async () => {
    stub({ "POST /ai-governance/exceptions/aie-1/approve": { status: 409, body: { code: "self_decision", message: "the requester cannot decide their own exception" } } });
    renderAt("/ai-governance");
    await screen.findByRole("table", { name: "Exception requests awaiting a decision" });
    await userEvent.click(screen.getByRole("button", { name: "Approve exc-ref-1" }));
    expect((await screen.findByText("self_decision")).textContent).toBe("self_decision");
    expect(screen.getByRole("button", { name: "Approve exc-ref-1" })).toBeTruthy();
  });

  it("is hidden for people who are not approvers (403)", async () => {
    stub({ "GET /ai-governance/exceptions/pending": { status: 403, body: { code: "forbidden", message: "forbidden" } } });
    renderAt("/ai-governance");
    await screen.findByRole("heading", { name: "Model inventory" });
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Exception requests awaiting your decision" })).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
