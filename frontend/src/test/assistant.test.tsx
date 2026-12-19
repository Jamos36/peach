// 16B contextual assistant panel: answers labeled hypothesis with citation chips that open the evidence drawer
// (live lookup: found or an explicit expired state), tool activity (query inspection), cancel of a pending
// request, plan proposal cards (launch needs an explicit confirm and sends token, plan and idempotency key; scope
// change requests), case switch clears the conversation, and nothing is written to browser storage.
// Structural, API-shaped fixtures only.
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import type { AskView, PlanProposal, PlanView } from "../api/assistant";
import { AssistantPanel } from "../assistant/AssistantPanel";
import { AssistantContextProvider, usePublishAssistantContext, type AssistantBase } from "../assistant/context";
import { ModulesContext } from "../modules";
import { STORAGE_ALLOWLIST } from "../workspace/storage";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const IV = { start: "2026-01-01T00:00:00Z", end: "2026-01-11T00:00:00Z" };
const DAY3 = { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" };
const REF1 = { source_id: "src-1", source_event_id: null, raw_locator: "row:2" };
const REF2 = { source_id: "src-1", source_event_id: null, raw_locator: "row:3" };
const LINK = (r: typeof REF1) => ({ ...r, url: null });
const ARGS = { source_id: "src-1", start: DAY3.start, end: DAY3.end, subject: null, event_id: null, cursor: null, page_size: 10 };

const ANSWER: AskView = {
  state: "answer", reason: null, temporary: true,
  scope: { job_id: "job-1", interval: IV, source_ids: ["src-1"], subject_ids: ["subj-a"], narrowed: false, finding_id: null },
  answer: { label: "hypothesis", text: "answer-1 [ev-1]", uncertainty: "unc-1", citations: [
    { id: "ev-1", ref: REF1, status: "found", link: LINK(REF1) },
    { id: "ev-2", ref: REF2, status: "found", link: LINK(REF2) },
  ] },
  activity: [
    { seq: 1, tool: "get_events", arguments: { ...ARGS, source_id: "src-9" }, outcome: "refused", code: "source_out_of_scope",
      events: null, event_ids: [], withheld: null, truncated: null, next_page: null, count: null },
    { seq: 2, tool: "get_events", arguments: ARGS, outcome: "ok", code: null, events: 2, event_ids: ["ev-1", "ev-2"], withheld: 0,
      truncated: false, next_page: false, count: null },
  ],
  usage: { requests: 2, input_tokens: 120, output_tokens: 30, tool_calls: 2, unmeasured_requests: 0 },
  model_provenance: { provider: "prov-1", model: "m-1" },
};

const PLAN = { case_id: "case-1", scope_id: "scope-1", subject_ids: ["subj-a"], source_ids: ["src-1"], interval: IV, modules: ["core"],
               analysis_mode: "survey", budgets: {}, retention: {}, test: true, purpose: "purpose-1" };
function proposal(over: Partial<PlanProposal> = {}): PlanView {
  return { state: "proposal", reason: null, missing: [], rejected: [], proposal: {
    proposal_id: "prop-1", outcome: "in_scope", plan: PLAN, plan_hash: "h-1",
    scope_delta: { base_scope_id: "scope-1", base_status: "approved", added_subject_ids: [], added_source_ids: [], interval_before: null, interval_after: null, reasons: [] },
    cost: { windows: 10, rows: 4, transfer_bytes: null, queries: 1, tokens: null, unknown: ["transfer_bytes", "tokens"], sources: [], unavailable_sources: [] },
    changes: [], expires_at: "2026-01-12T00:00:00Z", model_provenance: { provider: "prov-1", model: "m-1" }, launch_token: "tok-1", ...over } };
}

type Handler = (init: RequestInit | undefined, url: URL) => unknown;

/** fetch stub keyed by "METHOD /path" (query ignored); a handler may return a Promise to stay pending. */
function stub(routes: Record<string, Handler>) {
  const calls: { key: string; url: URL; init?: RequestInit }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://argus.internal");
    const key = `${init?.method ?? "GET"} ${url.pathname.replace(/^\/api\/v1/, "")}`;
    calls.push({ key, url, init });
    const h = routes[key];
    if (!h) return new Response(JSON.stringify({ code: "http_404", message: "Not Found" }), { status: 404 });
    const body = await h(init, url);
    return new Response(JSON.stringify(body), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

function Publisher({ base }: { base: AssistantBase }) {
  usePublishAssistantContext(base);
  return null;
}

function Harness() {
  const [base, setBase] = useState<AssistantBase>({ caseId: "case-1", jobId: "job-1" });
  return (
    <MemoryRouter>
      <ModulesContext.Provider value={modulesResponse([core, mod("assistant")])}>
        <AssistantContextProvider>
          <Publisher base={base} />
          <button type="button" onClick={() => setBase({ caseId: "case-2", jobId: "job-2" })}>switch case</button>
          <AssistantPanel id="assistant-panel" hidden={false} onClose={() => undefined} />
        </AssistantContextProvider>
      </ModulesContext.Provider>
    </MemoryRouter>
  );
}

async function askQuestion(text = "question-1") {
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText("Question"), text);
  await user.click(screen.getByRole("button", { name: "Ask" }));
  return user;
}

describe("assistant panel", () => {
  it("answers as a hypothesis in the shown context and sends the context and a request id", async () => {
    const calls = stub({ "POST /assistant/ask": () => ANSWER });
    render(<Harness />);
    const chips = screen.getByRole("list", { name: "Assistant context" });
    expect(within(chips).getByText("case-1")).toBeTruthy();
    expect(within(chips).getByText("job-1")).toBeTruthy();
    expect(screen.getByText(/Temporary: this conversation is kept in this page only/)).toBeTruthy();
    await askQuestion();
    expect(await screen.findByText("answer-1 [ev-1]")).toBeTruthy();
    expect(screen.getByText("Hypothesis")).toBeTruthy();
    const ask = calls.find((c) => c.key === "POST /assistant/ask")!;
    expect(JSON.parse(String(ask.init?.body))).toEqual({ case_id: "case-1", job_id: "job-1", question: "question-1", context: {} });
    expect((ask.init?.headers as Record<string, string>)["Inference-Request-Id"]).toMatch(/^[0-9a-f]{32}$/);
    expect(within(screen.getByRole("group", { name: "Citations" })).getAllByRole("button")).toHaveLength(2);
  });

  it("shows the exact structured tool calls, refusals included", async () => {
    stub({ "POST /assistant/ask": () => ANSWER });
    render(<Harness />);
    const user = await askQuestion();
    await user.click(await screen.findByText("Tool activity: 2 calls, 1 refused"));
    const rows = within(screen.getByRole("table", { name: "Tool calls" })).getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(within(rows[1]!).getByText("Refused: source_out_of_scope")).toBeTruthy();
    expect(rows[1]!.textContent).toContain("source src-9");
    expect(rows[2]!.textContent).toContain("page size 10");
    expect(rows[2]!.textContent).toContain("ev-1, ev-2");
  });

  it("opens a citation in the evidence drawer: the event, or an explicit expired state", async () => {
    stub({
      "POST /assistant/ask": () => ANSWER,
      "GET /investigations/job-1/evidence": (_i, url) => url.searchParams.get("locator") === "row:2"
        ? { job_id: "job-1", status: "found", reason: null, link: LINK(REF1),
            event: { timestamp: "2026-01-04T09:00:00+00:00", original_offset_minutes: 0, precision: "second", subject_ref: "subj-a",
                     action: "act-1", resource: "res-1", outcome: null, device_ref: null, process_name: null, mapping_version: "1", link: LINK(REF1) } }
        : { job_id: "job-1", status: "expired", reason: "run_data_expired", link: LINK(REF2), event: null },
    });
    render(<Harness />);
    const user = await askQuestion();
    await user.click(await screen.findByRole("button", { name: /Open evidence ev-1/ }));
    const drawer = await screen.findByRole("complementary", { name: "Evidence: ev-1 cited by the assistant" });
    expect(await within(drawer).findByText("Found at the source")).toBeTruthy();
    expect(within(drawer).getByText(/act-1/)).toBeTruthy();
    expect(within(drawer).getByText("row:2")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /Open evidence ev-2/ }));
    const expired = await screen.findByRole("complementary", { name: "Evidence: ev-2 cited by the assistant" });
    expect(await within(expired).findByText("Expired")).toBeTruthy();
    expect(within(expired).getByText("run_data_expired")).toBeTruthy();
  });

  it("clears the conversation and context when the case changes", async () => {
    stub({ "POST /assistant/ask": () => ANSWER });
    render(<Harness />);
    const user = await askQuestion();
    expect(await screen.findByText("answer-1 [ev-1]")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /Open evidence ev-1/ }));
    await user.click(screen.getByRole("button", { name: "switch case" }));
    expect(await screen.findByText(/Context changed to case case-2/)).toBeTruthy();
    expect(screen.queryByText("answer-1 [ev-1]")).toBeNull();
    expect(screen.queryByText(/question-1/)).toBeNull();
    expect(screen.queryByRole("complementary", { name: /cited by the assistant/ })).toBeNull();
    const chips = screen.getByRole("list", { name: "Assistant context" });
    expect(within(chips).getByText("case-2")).toBeTruthy();
    expect(within(chips).queryByText("case-1")).toBeNull();
  });

  it("cancels a pending answer with its request id", async () => {
    const calls = stub({
      "POST /assistant/ask": (init) => new Promise((_, reject) => init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")))),
    });
    render(<Harness />);
    const user = await askQuestion();
    expect(await screen.findByText("Answering…")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Ask" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByText("Cancelled. Nothing was kept.")).toBeTruthy();
    const id = (calls.find((c) => c.key === "POST /assistant/ask")!.init?.headers as Record<string, string>)["Inference-Request-Id"];
    expect(calls.some((c) => c.key === `POST /inference/requests/${id}/cancel`)).toBe(true);
    expect(screen.getByRole("button", { name: "Ask" })).toBeTruthy();
  });

  it("launches an in-scope plan only after an explicit confirm, with token, plan and idempotency key", async () => {
    const calls = stub({
      "POST /assistant/plan": () => proposal(),
      "POST /assistant/plan/prop-1/launch": () => ({ job_id: "job-9" }),
    });
    render(<Harness />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("radio", { name: "Propose a run" }));
    await user.type(screen.getByLabelText("Run request"), "request-1");
    await user.click(screen.getByRole("button", { name: "Propose" }));
    const card = await screen.findByRole("region", { name: "Plan proposal" });
    expect(within(card).getByText("Inside approved scope")).toBeTruthy();
    expect(within(card).getByLabelText("Estimate").textContent).toContain("transfer bytes unknown");
    expect(JSON.parse(String(calls.find((c) => c.key === "POST /assistant/plan")!.init?.body))).toEqual({ case_id: "case-1", request: "request-1" });
    await user.click(within(card).getByRole("button", { name: "Launch…" }));
    expect(calls.some((c) => c.key.endsWith("/launch"))).toBe(false); // nothing launched before the confirm
    await user.click(within(card).getByRole("button", { name: "Confirm launch" }));
    expect(await within(card).findByText(/Run queued/)).toBeTruthy();
    const launch = calls.find((c) => c.key === "POST /assistant/plan/prop-1/launch")!;
    expect(JSON.parse(String(launch.init?.body))).toEqual({ launch_token: "tok-1", plan: PLAN });
    expect((launch.init?.headers as Record<string, string>)["Idempotency-Key"]).toMatch(/^[0-9a-f]{32}$/);
    expect(within(card).getByRole("link", { name: "Open investigation job-9" })).toBeTruthy();
  });

  it("shows a scope change with its exact delta and requests it, never offering a launch", async () => {
    const calls = stub({
      "POST /assistant/plan": () => proposal({ outcome: "scope_change", launch_token: null, cost: null, plan: { ...PLAN, scope_id: null, subject_ids: ["subj-a", "subj-b"] },
        scope_delta: { base_scope_id: "scope-1", base_status: "approved", added_subject_ids: ["subj-b"], added_source_ids: [], interval_before: null,
                       interval_after: null, reasons: ["subject_out_of_scope"] } }),
      "POST /assistant/plan/prop-1/request-scope": () => ({ scope_id: "scope-2", status: "pending" }),
    });
    render(<Harness />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("radio", { name: "Propose a run" }));
    await user.type(screen.getByLabelText("Run request"), "request-1");
    await user.click(screen.getByRole("button", { name: "Propose" }));
    const card = await screen.findByRole("region", { name: "Scope change proposal" });
    const delta = within(card).getByRole("list", { name: "Scope change" });
    expect(delta.textContent).toContain("Added subjects: subj-b");
    expect(delta.textContent).toContain("subject_out_of_scope");
    expect(within(card).queryByRole("button", { name: /Launch/ })).toBeNull();
    await user.click(within(card).getByRole("button", { name: "Request scope change" }));
    expect(within(card).getByText(/Give the UTC date/)).toBeTruthy();
    await user.type(within(card).getByLabelText("Valid until (UTC date)"), "2026-02-01");
    await user.click(within(card).getByRole("button", { name: "Request scope change" }));
    expect(await within(card).findByText(/is pending approval/)).toBeTruthy();
    const req = calls.find((c) => c.key === "POST /assistant/plan/prop-1/request-scope")!;
    expect(JSON.parse(String(req.init?.body))).toEqual({ valid_until: "2026-02-01T00:00:00Z" });
  });

  it("writes nothing of the conversation to browser storage", async () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    stub({ "POST /assistant/ask": () => ANSWER, "POST /assistant/plan": () => proposal() });
    render(<Harness />);
    const user = await askQuestion("question-zq");
    expect(await screen.findByText("answer-1 [ev-1]")).toBeTruthy();
    await user.click(screen.getByRole("radio", { name: "Propose a run" }));
    await user.type(screen.getByLabelText("Run request"), "request-zq");
    await user.click(screen.getByRole("button", { name: "Propose" }));
    await screen.findByRole("region", { name: "Plan proposal" });
    expect(setItem).not.toHaveBeenCalled();
    expect(sessionStorage.length).toBe(0);
    for (let i = 0; i < localStorage.length; i++) expect(STORAGE_ALLOWLIST).toContain(localStorage.key(i));
    setItem.mockRestore();
  });
});

describe("assistant in the shell", () => {
  it("offers the panel only when the assistant module is available", async () => {
    const analyst = { user_id: "user-a", username: "user-a", roles: ["analyst"] };
    stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core, mod("assistant")]) } });
    const { unmount } = renderAt("/");
    const open = await screen.findByRole("button", { name: "Assistant" });
    expect(open.getAttribute("aria-expanded")).toBe("false");
    await userEvent.click(open);
    expect(open.getAttribute("aria-expanded")).toBe("true");
    const panel = screen.getByRole("complementary", { name: "Assistant" });
    expect(within(panel).getByText("Open a case, investigation or finding to ask about it.")).toBeTruthy();
    unmount();
    stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core, mod("assistant", { status: "dependency_missing" })]) } });
    renderAt("/");
    await screen.findByRole("button", { name: "Collapse navigation" });
    expect(screen.queryByRole("button", { name: "Assistant" })).toBeNull();
  });

  it.each([["admin"], ["approver"], ["alert_reviewer"]])(
    "is not offered to the %s role, which cannot use it (browser e2e finding)", async (role) => {
      stubApi({ "/auth/me": { body: { user_id: "user-x", username: "user-x", roles: [role] } },
                "/modules": { body: modulesResponse([core, mod("assistant")]) } });
      renderAt("/");
      await screen.findByRole("button", { name: "Collapse navigation" });
      expect(screen.queryByRole("button", { name: "Assistant" })).toBeNull();
    });
});
