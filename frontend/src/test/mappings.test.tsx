// 13B on the finding page (21B): framework mapping suggestions (rules and model), abstention as a valid result,
// analyst decisions with a required reason and the latest base version, and unavailable states in words.
// Structural, API-shaped fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { FindingView } from "../api/analysis";
import type { MappingResult, MappingsView } from "../api/frameworks";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const PERIOD = { start: "2026-01-04T00:00:00Z", end: "2026-01-05T00:00:00Z" };
const SNAP = { framework: "attack" as const, version: "v-1", sha256: "a".repeat(64) };
const analyst = { user_id: "user-2", username: "analyst-1", roles: ["analyst"] };
const reviewer = { user_id: "user-3", username: "reviewer-1", roles: ["alert_reviewer"] };

function view(version: number): FindingView {
  return {
    finding: { finding_id: "fnd-1", version, run_id: "run-1", subject_ref: "subj-a", period: PERIOD, claims: [], event_refs: [],
               comparison: null, uncertainty: "unc-1", contrary_evidence: [], missing_evidence: [],
               disposition: { state: "pending", analyst: null, decided_at: null, reason: null }, model_provenance: null,
               severity: null, evidence_confidence: null, novelty: null },
    case_id: "case-1", job_id: "job-1", candidate_id: "cand-1", basis: {} as FindingView["basis"], review_state: "complete",
    created_by: "user-1", created_at: "2026-01-06T00:00:00Z", expires_at: null, latest_version: version, publishable: false,
    publication_block: "discovery_only", removed_claims: [],
  };
}

function mappings(version: number, rows: MappingsView["mappings"] = []): MappingsView {
  return { finding_id: "fnd-1", version, latest_version: version, catalogs: { attack: SNAP, atlas: null }, mappings: rows };
}

const SUGGESTED: MappingResult = {
  state: "suggested", reasons: [], catalogs: { attack: SNAP, atlas: null }, local_mappings_version: 1,
  facts: [{ fact_id: "kind-1=value-1", kind: "kind-1", value: "value-1", category: "behavior", origin: "record" }],
  missing: [], rejected: [], model: { state: "not_requested", reason: null, provenance: null },
  suggestions: [{ framework: "attack", external_id: "T0001", name: "technique-1", kind: "technique", source: "rule", rule_id: "map-1",
                  matched_facts: ["kind-1=value-1"], contrary_facts: ["kind-2=value-2"], rationale: null, snapshot: SNAP }],
};

const ABSTAINED: MappingResult = {
  ...SUGGESTED, state: "abstained", reasons: ["download_or_presence_only"], suggestions: [],
  model: { state: "abstained", reason: null, provenance: { provider: "prov-1", model: "m-1" } },
};

const common = (extra: Parameters<typeof stubApi>[0]) => ({
  "/modules": { body: modulesResponse([core, mod("frameworks")]) },
  "/findings/fnd-1/evidence": { body: { finding_id: "fnd-1", version: 1, job_id: "job-1", total: 0, offset: 0, items: [] } },
  "GET /findings/fnd-1/challenges": { status: 404, body: { code: "http_404", message: "Not Found" } },
  ...extra,
});

describe("framework mappings on the finding page", () => {
  it("suggests by rule, shows matched and contrary facts and accepts with a reason and the base version", async () => {
    let versions = [view(1)];
    let sent: unknown = null;
    stubApi(common({
      "/auth/me": { body: analyst },
      "/findings/fnd-1/versions": () => ({ body: versions }),
      "GET /findings/fnd-1/mappings": () => ({ body: versions.length > 1
        ? mappings(2, [{ snapshot_active: true, mapping: { framework: "attack", technique_id: "T0001", catalog_version: "v-1",
            catalog_sha256: SNAP.sha256, analyst_decision: "accepted", matched_facts: ["kind-1=value-1"], contrary_facts: [],
            source: "rule", rule_id: "map-1", edited_from: null, decided_by: "analyst-1", decided_at: "2026-01-07T00:00:00Z", note: "reason-1" } }])
        : mappings(1) }),
      "POST /findings/fnd-1/mappings/suggest": { body: SUGGESTED },
      "POST /findings/fnd-1/mappings/decide": (init) => {
        sent = JSON.parse(String(init?.body));
        versions = [view(1), view(2)];
        return { status: 201, body: view(2) };
      },
    }));
    renderAt("/findings/fnd-1");
    const section = await screen.findByRole("region", { name: "Framework mappings" });
    expect(await within(section).findByText("No technique decided for this version.")).toBeTruthy();
    await userEvent.click(within(section).getByRole("button", { name: "Suggest mappings" }));
    const s = await within(section).findByLabelText("Suggestion ATT&CK T0001");
    expect(within(s).getByText(/kind-1=value-1/)).toBeTruthy();
    expect(within(s).getByText(/kind-2=value-2/)).toBeTruthy();
    await userEvent.click(within(s).getByRole("button", { name: "Accept" }));
    expect(await within(s).findByRole("alert")).toBeTruthy(); // reason required
    await userEvent.type(within(s).getByLabelText("Reason (required)"), "reason-1");
    await userEvent.click(within(s).getByRole("button", { name: "Accept" }));
    // the page reloads with version 2: a new section lists the accepted mapping
    expect(await screen.findByRole("option", { name: "2 (latest)" })).toBeTruthy();
    const after = await screen.findByRole("region", { name: "Framework mappings" });
    expect(await within(after).findByText("accepted")).toBeTruthy();
    expect(within(after).getByText("T0001")).toBeTruthy();
    expect(sent).toEqual({ base_version: 1, decisions: [{ framework: "attack", external_id: "T0001", decision: "accepted",
      source: "rule", rule_id: "map-1", matched_facts: ["kind-1=value-1"], contrary_facts: ["kind-2=value-2"], note: "reason-1" }] });
    expect(await screen.findByRole("option", { name: "2 (latest)" })).toBeTruthy();
  });

  it("edits a suggestion to another ID and shows the server's refusal code", async () => {
    let sent: { decisions: unknown[] } | null = null;
    stubApi(common({
      "/auth/me": { body: analyst },
      "/findings/fnd-1/versions": { body: [view(1)] },
      "GET /findings/fnd-1/mappings": { body: mappings(1) },
      "POST /findings/fnd-1/mappings/suggest": { body: SUGGESTED },
      "POST /findings/fnd-1/mappings/decide": (init) => {
        sent = JSON.parse(String(init?.body));
        return { status: 422, body: { code: "mapping_rejected", message: "attack T9999: unknown_id", details: { reason: "unknown_id" } } };
      },
    }));
    renderAt("/findings/fnd-1");
    const section = await screen.findByRole("region", { name: "Framework mappings" });
    await userEvent.click(within(section).getByRole("button", { name: "Suggest mappings" }));
    const s = await within(section).findByLabelText("Suggestion ATT&CK T0001");
    await userEvent.type(within(s).getByLabelText("Edited technique ID"), "T9999");
    await userEvent.type(within(s).getByLabelText("Reason (required)"), "reason-2");
    await userEvent.click(within(s).getByRole("button", { name: "Edit" }));
    expect(await within(s).findByText(/mapping_rejected/)).toBeTruthy();
    expect(sent!.decisions[0]).toMatchObject({ external_id: "T9999", decision: "accepted", source: "analyst", edited_from: "T0001" });
  });

  it("shows an abstention from rules and model as a valid result", async () => {
    let url = "";
    stubApi(common({
      "/auth/me": { body: analyst },
      "/findings/fnd-1/versions": { body: [view(1)] },
      "GET /findings/fnd-1/mappings": { body: mappings(1) },
      "POST /findings/fnd-1/mappings/suggest?model=true": () => { url = "model"; return { body: ABSTAINED }; },
    }));
    renderAt("/findings/fnd-1");
    const section = await screen.findByRole("region", { name: "Framework mappings" });
    await userEvent.click(within(section).getByRole("button", { name: "Suggest with model" }));
    expect(await within(section).findByText(/No technique: abstention is a valid answer/)).toBeTruthy();
    expect(within(section).getByText(/download_or_presence_only/)).toBeTruthy();
    expect(within(section).getByText(/Model: abstained/)).toBeTruthy();
    expect(url).toBe("model");
  });

  it("hides suggestions and decisions from users without investigations.write", async () => {
    stubApi(common({
      "/auth/me": { body: reviewer },
      "/findings/fnd-1/versions": { body: [view(1)] },
      "GET /findings/fnd-1/mappings": { body: mappings(1) },
    }));
    renderAt("/findings/fnd-1");
    const section = await screen.findByRole("region", { name: "Framework mappings" });
    expect(within(section).queryByRole("button", { name: "Suggest mappings" })).toBeNull();
    expect(within(section).getByText(/Deciding mappings needs the investigations.write permission/)).toBeTruthy();
  });
});

describe("framework mappings unavailable", () => {
  it("says the mapping is not configured, with its code", async () => {
    stubApi(common({
      "/auth/me": { body: analyst },
      "/findings/fnd-1/versions": { body: [view(1)] },
      "GET /findings/fnd-1/mappings": { body: mappings(1) },
      "POST /findings/fnd-1/mappings/suggest": { body: { ...SUGGESTED, state: "unavailable", reasons: ["config_unset"], suggestions: [], facts: [] } },
    }));
    renderAt("/findings/fnd-1");
    const section = await screen.findByRole("region", { name: "Framework mappings" });
    await userEvent.click(within(section).getByRole("button", { name: "Suggest mappings" }));
    expect(await within(section).findByText(/not configured on this server/)).toBeTruthy();
    expect(within(section).getByText("config_unset")).toBeTruthy();
  });

  it("is absent when the frameworks module is off", async () => {
    stubApi({
      "/auth/me": { body: analyst },
      "/modules": { body: modulesResponse([core]) },
      "/findings/fnd-1/versions": { body: [view(1)] },
      "/findings/fnd-1/evidence": { body: { finding_id: "fnd-1", version: 1, job_id: "job-1", total: 0, offset: 0, items: [] } },
    });
    renderAt("/findings/fnd-1");
    expect(await screen.findByText("Versions")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Framework mappings" })).toBeNull();
  });
});
