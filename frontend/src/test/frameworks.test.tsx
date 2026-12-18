// 13C: framework coverage matrix. Separate dimensions per cell with text and non-colour indicators, a table
// alternative, a drill panel and the module gate. Structural, API-shaped fixtures only (see AGENTS.md).
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Cell, CellDetail, Matrix } from "../api/frameworks";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const fwMod = mod("frameworks", { ui_routes: ["/frameworks"] });
const SNAP = { framework: "attack" as const, version: "17.1", sha256: "a".repeat(64) };

function cell(id: string, over: Partial<Cell> = {}): Cell {
  return {
    external_id: id, name: `name-${id}`, kind: "technique", parent: null, tactics: ["TA0002"],
    availability: { state: "unknown", reason: "no_data_source_mapping", required_any_of: [], uncovered: [], sources: {} },
    implementation: { state: "none", reason: null, counts: {} },
    validation: { state: "no_detection_rules", reason: null, replays: null, shadow_runs: null },
    observation: { findings: 0, cases: 0 },
    confirmation: { accepted: 0, rejected: 0, pending: 0 },
    ...over,
  };
}

const T1059 = cell("T1059", {
  availability: { state: "degraded", reason: null, required_any_of: ["process_launch"], uncovered: ["process_launch"], sources: { degraded: 1 } },
  implementation: { state: "approved", reason: null, counts: { approved: 1, approved_for_shadow: 1 } },
  validation: { state: "validated", reason: null, replays: 1, shadow_runs: 2 },
  observation: { findings: 1, cases: 1 },
  confirmation: { accepted: 1, rejected: 1, pending: 0 },
});
const SUB = cell("T1059.001", { kind: "subtechnique", parent: "T1059" });

const MATRIX: Matrix = {
  snapshot: SNAP, active: true, coverage_config: "configured", rules_dimensions: "available",
  tactics: [{ external_id: "TA0002", name: "name-TA0002", techniques: ["T1059", "T1059.001"] }],
  cells: [T1059, SUB],
  unmatched: [{ external_id: "T1086", retired: "revoked", rules: 0, findings: 1 }],
};

const DETAIL: CellDetail = {
  snapshot: SNAP, cell: T1059, description: "desc",
  sources: [{ source_id: "src-1", name: "source-1", kind: "file_export", state: "degraded", reason: "disconnected",
              module_status: "available", last_success_at: "2026-01-01T00:00:00Z", last_failure_at: "2026-01-02T00:00:00Z",
              last_failure_code: "source_unavailable", observations: ["process_launch"] }],
  rules: [{ kind: "mapping_rule", rule_id: "lm-1", revision: null, name: "pol-1", state: "approved" },
          { kind: "detection_rule", rule_id: "rul-1", revision: 2, name: "rule-1", state: "approved_for_shadow" }],
  validation: [{ rule_id: "rul-1", revision: 2, replay_ids: ["rpl-1"], replays_unevaluated: 0, shadow_runs: 2,
                 shadow_inputs_unavailable: 0, shadow_match_days: 1 }],
  findings: [{ finding_id: "fnd-1", version: 2, case_id: "case-1", decision: "accepted", catalog_version: "17.0",
               catalog_sha256: null, snapshot_matches: false, source: "analyst", decided_at: null }],
};

const LIST = { attack: { active: SNAP, versions: [SNAP] }, atlas: { active: null, versions: [] } };

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core, fwMod]) }, "/frameworks": { body: LIST },
    "/frameworks/attack/matrix": { body: MATRIX }, "/frameworks/attack/matrix/T1059": { body: DETAIL }, ...extra,
  });
}

const grid = () => screen.findByRole("group", { name: "ATT&CK 17.1 matrix: Data availability" });

describe("Framework coverage", () => {
  it("shows tactic columns with technique cells whose indicator is stated in words, a glyph and a pattern", async () => {
    stub();
    renderAt("/frameworks");
    const g = await grid();
    const col = within(g).getByRole("region", { name: "name-TA0002 (TA0002)" });
    const btn = within(col).getByRole("button", { name: /^T1059 name-T1059\. Data availability: Degraded/ });
    const ind = btn.querySelector(".fw-ind")!;
    expect(ind.getAttribute("data-value")).toBe("degraded");
    expect(ind.getAttribute("data-pattern")).toBe("dotted");
    expect(ind.textContent).toContain("◐");
    expect(ind.textContent).toContain("Degraded");
    expect(ind.textContent).toContain("no available source for process_launch");
    const sub = within(col).getByRole("button", { name: /^T1059\.001 .*Data availability: Unknown, technique not in the data-source mapping/ });
    expect(sub.querySelector(".fw-ind")!.getAttribute("data-pattern")).toBe("hatched");
    expect(screen.getByText(/never combined into a score/)).toBeTruthy();
    expect(screen.getByRole("table", { name: "Recorded IDs not in this snapshot" })).toBeTruthy();
  });

  it("switches the grid between dimensions without merging them", async () => {
    stub();
    renderAt("/frameworks");
    await grid();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Dimension" }), "validation");
    const g = await screen.findByRole("group", { name: "ATT&CK 17.1 matrix: Validation" });
    expect(within(g).getByRole("button", { name: /^T1059 .*Validation: Validated, 1 replay, 2 shadow runs/ })).toBeTruthy();
    expect(within(g).getByRole("button", { name: /^T1059\.001 .*Validation: No detection rule/ })).toBeTruthy();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Dimension" }), "confirmation");
    expect(await screen.findByRole("button", { name: /^T1059 .*Analyst confirmation: Accepted, 1 accepted · 1 rejected · 0 pending/ })).toBeTruthy();
  });

  it("offers a table alternative with every dimension in its own column", async () => {
    stub();
    renderAt("/frameworks");
    await grid();
    await userEvent.click(screen.getByRole("button", { name: "Table" }));
    const table = await screen.findByRole("table", { name: "ATT&CK 17.1 coverage by technique" });
    const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["Technique", "Name", "Tactics", "Data availability", "Rule implementation", "Validation",
                             "Observation", "Analyst confirmation"]);
    const row = within(table).getAllByRole("row").find((r) => r.textContent!.includes("name-T1059") && !r.textContent!.includes("T1059.001"))!;
    const text = within(row).getAllByRole("cell").map((c) => c.textContent);
    expect(text[3]).toContain("Degraded");
    expect(text[4]).toContain("Approved rule");
    expect(text[5]).toContain("Validated");
    expect(text[6]).toContain("1 finding");
    expect(text[7]).toContain("1 accepted · 1 rejected");
  });

  it("drills into a cell: sources with status, rules, replay ids and findings of the reader's cases", async () => {
    stub();
    renderAt("/frameworks");
    await userEvent.click(within(await grid()).getByRole("button", { name: /^T1059 name-T1059/ }));
    const drill = await screen.findByRole("complementary", { name: "T1059" });
    const sources = await within(drill).findByRole("table", { name: "Sources for this technique" });
    expect(within(sources).getByText("source-1")).toBeTruthy();
    expect(within(sources).getByText(/disconnected/)).toBeTruthy();
    expect(within(drill).getByText(/Mapping rule/)).toBeTruthy();
    expect(within(drill).getByText("rpl-1")).toBeTruthy();
    const link = within(drill).getByRole("link", { name: "fnd-1" });
    expect(link.getAttribute("href")).toBe("/findings/fnd-1");
    expect(within(drill).getByText(/mapped against 17.0/)).toBeTruthy();
    await userEvent.click(within(drill).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("complementary", { name: "T1059" })).toBeNull();
  });

  it("states unknown dimensions with their reason", async () => {
    stub({ "/frameworks/attack/matrix": { body: { ...MATRIX, coverage_config: "config_unset", rules_dimensions: "module_unavailable",
      cells: [cell("T1059", { implementation: { state: "unknown", reason: "module_unavailable", counts: {} },
                              availability: { state: "unknown", reason: "config_unset", required_any_of: [], uncovered: [], sources: {} } })],
      tactics: [{ external_id: "TA0002", name: "name-TA0002", techniques: ["T1059"] }], unmatched: [] } } });
    renderAt("/frameworks?dim=implementation");
    expect(await screen.findByText(/no approved data-source mapping \(framework_coverage.json\)/)).toBeTruthy();
    expect(screen.getByText(/Rule implementation and validation are unknown: module unavailable/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Rule implementation: Unknown, module unavailable/ })).toBeTruthy();
  });

  it("shows an empty state when no framework is imported", async () => {
    stub({ "/frameworks": { body: { attack: { active: null, versions: [] }, atlas: { active: null, versions: [] } } } });
    renderAt("/frameworks");
    expect(await screen.findByRole("heading", { name: "No framework imported" })).toBeTruthy();
  });

  it("does not mount the page when the frameworks module is unavailable", async () => {
    const fetch = stubApi({ "/modules": { body: modulesResponse([core, mod("frameworks", { ui_routes: ["/frameworks"], status: "disabled" })]) } });
    renderAt("/frameworks");
    expect(await screen.findByText(/Disabled/)).toBeTruthy();
    expect(fetch.mock.calls.some(([u]) => String(u).includes("/frameworks"))).toBe(false);
  });
});
