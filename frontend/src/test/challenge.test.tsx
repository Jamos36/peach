// 08C: finding challenge on the finding page: verdict chips, conflicting evidence, model-unavailable statement,
// analyst decisions with a required reason, removed claims, rejection and bounded deeper context.
// Structural, API-shaped fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Claim, FindingView } from "../api/analysis";
import type { ChallengeRecord, ChallengesView } from "../api/challenge";
import { core, modulesResponse, renderAt, stubApi } from "./fixtures";

const REF = { source_id: "src-1", source_event_id: null, raw_locator: "row:2" };
const REF3 = { source_id: "src-1", source_event_id: null, raw_locator: "row:3" };
const PERIOD = { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" };

function view(version: number, claims: Claim[], over: Partial<FindingView> = {}, contrary: Claim[] = []): FindingView {
  return {
    finding: { finding_id: "fnd-1", version, run_id: "run-1", subject_ref: "subj-a", period: PERIOD, claims, event_refs: [REF],
               comparison: null, uncertainty: "unc-1", contrary_evidence: contrary, missing_evidence: [],
               disposition: { state: "pending", analyst: null, decided_at: null, reason: null }, model_provenance: null,
               severity: null, evidence_confidence: null, novelty: null },
    case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: {} as FindingView["basis"], review_state: "complete",
    created_by: "user-1", created_at: "2026-01-06T00:00:00Z", expires_at: null, latest_version: version, publishable: false,
    publication_block: "discovery_only", removed_claims: [], ...over,
  };
}

const V1 = view(1, [{ text: "claim-1", kind: "observed", event_refs: [REF] }, { text: "claim-2", kind: "observed", event_refs: [REF3] }]);
const V2 = view(2, [{ text: "claim-2", kind: "observed", event_refs: [REF3], verification: "unresolved", verification_reason: "challenge_unsupported" }], {
  removed_claims: [{ claim: V1.finding.claims[0]!, by: "challenge", reason: "challenge_contradicted", record_id: "chl-1", at: "2026-01-07T00:00:00Z" }],
}, [{ text: "conflict-1", kind: "observed", event_refs: [REF3] }]);

const RECORD: ChallengeRecord = {
  record_id: "chl-1", finding_id: "fnd-1", kind: "challenge", base_version: 1, result_version: 2, analyst: "user-a",
  at: "2026-01-07T00:00:00Z", reason: null, consequential: ["analyst_requested"], interval: PERIOD, requested: null, clipped: false,
  context: [], refs: [], decision: null,
  outcomes: [
    { claim: 0, text: "claim-1", deterministic: { claim: 0, outcome: "passed", reasons: [], notes: [] },
      model: { claim: 0, verdict: "contradicted", event_refs: [REF3], note: "", reason: null }, final: "contradicted", reason: "challenge_contradicted", action: "removed" },
    { claim: 1, text: "claim-2", deterministic: { claim: 1, outcome: "passed", reasons: [], notes: ["count_unknown"] },
      model: { claim: 1, verdict: "unsupported", event_refs: [], note: "", reason: null }, final: "unsupported", reason: "challenge_unsupported", action: "labeled_unresolved" },
  ],
  model: { state: "complete", reason: null, draft: {
    verdicts: [], conflicting_evidence: [{ text: "conflict-1", event_refs: [REF3] }], dropped_conflicts: 0, alternative_explanations: [],
    uncertainty: "unc-c", scope_violations: [], events_retrieved: 2, model_provenance: { provider: "prov-2", model: "m-2" } } },
};

function challenges(over: Partial<ChallengesView> = {}): ChallengesView {
  return { finding_id: "fnd-1", latest_version: 1, consequential: [], model: { available: true, reason: null },
           deepen: { max_days: 2, remaining: 1 }, records: [], ...over };
}

const EVIDENCE = { body: { finding_id: "fnd-1", version: 1, job_id: "job-1", total: 0, offset: 0, items: [] } };

describe("finding challenge", () => {
  it("runs a challenge and shows verdict chips, removed claims and conflicting evidence", async () => {
    let versions = [V1];
    let sent: unknown = null;
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": () => ({ body: versions }),
      "/findings/fnd-1/evidence": EVIDENCE,
      "GET /findings/fnd-1/challenges": () => ({ body: challenges(versions.length > 1 ? { latest_version: 2, records: [RECORD] } : { consequential: ["severity"] }) }),
      "POST /findings/fnd-1/challenge": (init) => {
        sent = JSON.parse(String(init?.body));
        versions = [V1, V2];
        return { body: { record: RECORD, finding: V2 } };
      },
    });
    renderAt("/findings/fnd-1");
    expect(await screen.findByText("Challenge recommended")).toBeTruthy();
    expect(screen.getByText("severity")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Challenge" }));
    const result = await screen.findByLabelText("Challenge result");
    expect(sent).toEqual({ base_version: 1 });
    expect(within(result).getByText("contradicted")).toBeTruthy();
    expect(within(result).getByText("unsupported")).toBeTruthy();
    expect(within(result).getByText(/Wrote version 2/)).toBeTruthy();
    expect(within(within(result).getByLabelText("Conflicting evidence")).getByText("conflict-1")).toBeTruthy();
    // The page now shows version 2: the claim labeled unresolved, the removed claim and the conflicting evidence.
    expect(await screen.findByText("Removed claims")).toBeTruthy();
    expect(screen.getAllByText("unresolved").length).toBeGreaterThan(0);
    expect(screen.getByText("Conflicting evidence and alternative explanations")).toBeTruthy();
    expect(screen.getByRole("form", { name: /Decision on claim: claim-1 \(removed by challenge/ })).toBeTruthy();
  });

  it("states when the model challenge is unavailable", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": { body: [V1] },
      "/findings/fnd-1/evidence": EVIDENCE,
      "/findings/fnd-1/challenges": { body: challenges({ model: { available: false, reason: "module_unavailable" } }) },
    });
    renderAt("/findings/fnd-1");
    expect(await screen.findByText(/Model challenge unavailable \(module unavailable\); only the checks run/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Challenge" })).toBeTruthy();
  });

  it("needs a reason for decisions and sends the override", async () => {
    let sent: unknown = null;
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": { body: [V1] },
      "/findings/fnd-1/evidence": EVIDENCE,
      "/findings/fnd-1/challenges": { body: challenges() },
      "POST /findings/fnd-1/claims/1/decision": (init) => {
        sent = JSON.parse(String(init?.body));
        return { status: 201, body: { record: { ...RECORD, kind: "decision", outcomes: [] }, finding: V1 } };
      },
    });
    renderAt("/findings/fnd-1");
    const form = await screen.findByRole("form", { name: "Decision on claim: claim-2" });
    await userEvent.click(within(form).getByRole("button", { name: "Apply" }));
    expect(within(form).getByText("Give the reason for this decision.")).toBeTruthy();
    expect(sent).toBeNull();
    await userEvent.type(within(form).getByLabelText("Reason (required)"), "why-1");
    await userEvent.click(within(form).getByRole("button", { name: "Apply" }));
    await screen.findAllByLabelText("Challenge result");
    expect(sent).toEqual({ base_version: 1, decision: "accept", reason: "why-1", target: "active" });
  });

  it("rejects with a reason and requests bounded deeper context", async () => {
    const posts: Record<string, unknown> = {};
    const reply = (key: string) => (init?: RequestInit) => {
      posts[key] = JSON.parse(String(init?.body));
      return { body: { record: { ...RECORD, kind: key === "deepen" ? "deepen" : "reject", outcomes: [] }, finding: V1 } };
    };
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": { body: [V1] },
      "/findings/fnd-1/evidence": EVIDENCE,
      "/findings/fnd-1/challenges": { body: challenges() },
      "POST /findings/fnd-1/reject": reply("reject"),
      "POST /findings/fnd-1/deepen": reply("deepen"),
    });
    renderAt("/findings/fnd-1");
    const deepen = await screen.findByRole("form", { name: "Request deeper context" });
    expect(within(deepen).getByText(/up to 2 day\(s\) on each side, never past the run\. 1 request\(s\) left/)).toBeTruthy();
    const before = within(deepen).getByLabelText("Days before") as HTMLInputElement;
    expect(before.max).toBe("2");
    await userEvent.clear(before);
    await userEvent.type(before, "2");
    await userEvent.type(within(deepen).getByLabelText("Reason (required)"), "wider-1");
    await userEvent.click(within(deepen).getByRole("button", { name: "Request deeper context" }));
    await screen.findAllByLabelText("Challenge result");
    expect(posts.deepen).toEqual({ base_version: 1, before: 2, after: 1, reason: "wider-1" });
    const reject = screen.getByRole("form", { name: "Reject finding" });
    await userEvent.type(within(reject).getByLabelText("Reason (required)"), "not-1");
    await userEvent.click(within(reject).getByRole("button", { name: "Reject" }));
    await screen.findAllByLabelText("Challenge result");
    expect(posts.reject).toEqual({ base_version: 1, reason: "not-1" });
  });

  it("disables deeper context when no requests remain", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": { body: [V1] },
      "/findings/fnd-1/evidence": EVIDENCE,
      "/findings/fnd-1/challenges": { body: challenges({ deepen: { max_days: 2, remaining: 0 } }) },
    });
    renderAt("/findings/fnd-1");
    const deepen = await screen.findByRole("form", { name: "Request deeper context" });
    expect((within(deepen).getByRole("button", { name: "Request deeper context" }) as HTMLButtonElement).disabled).toBe(true);
  });
});
