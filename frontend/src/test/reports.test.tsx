// 17B: the case report panel. Preview is inert (text in a pre, HTML only in a sandboxed frame with no permissions),
// sign-off sends the previewed content hash, a changed case asks for a new preview, and signed versions export to a
// server download link. 17C: only available formats are offered; briefings and binary formats download from the
// server. Structural, API-shaped fixtures and adversarial markers only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { ReportDraft, ReportFormat, ReportFormatInfo, ReportVersion } from "../api/reports";
import { core, modulesResponse, renderAt, stubApi } from "./fixtures";

const ME = { user_id: "user-1", username: "user-a", roles: ["analyst"] };
const SHA = "c".repeat(64);
const EVIL = "<script>alert(1)</script> [x](javascript:alert(2))";

const FORMAT_LABELS: [ReportFormat, string][] = [
  ["md", "Markdown"], ["html", "HTML"], ["csv", "CSV"], ["json", "JSON"], ["pdf", "PDF"], ["docx", "Word (DOCX)"],
  ["xlsx", "Excel (XLSX)"],
];
function formats(unavailable: ReportFormat[] = []): ReportFormatInfo[] {
  return FORMAT_LABELS.map(([format, label]) => ({
    format, label, extension: format, content_type: "", previewable: ["md", "html", "csv", "json"].includes(format),
    available: !unavailable.includes(format), reason: unavailable.includes(format) ? "renderer_unavailable" : null,
  }));
}

function draft(format: ReportFormat, rendered: string | null, profile = "full", briefing = false): ReportDraft {
  return {
    content_sha256: SHA, profiles: { full: [] }, format, rendered, briefing,
    model: {
      kind: "report/1", scope: { kind: "case", case_id: "case-1", job_id: null, finding_id: null },
      generated_at: "2026-01-05T00:00:00Z", redaction: { profile, exclude: [] },
      runs: [{ job_id: "job-1", run_id: "run-1" }], findings: [{ finding_id: "fnd-1", version: 1, job_id: "job-1" }],
      recommendations: null, sign_off: null,
      totals: { runs: 1, findings: 1, claims: 2, event_refs: 3, evidence_live: 3, evidence_preserved: 0, evidence_unresolved: 0,
                alerts: 0, windows_gap: 0, events_examined: null },
    },
  };
}

const VERSION: ReportVersion = {
  version_id: "rpt-1", case_id: "case-1", scope: { kind: "case", case_id: "case-1", job_id: null, finding_id: null }, version: 1,
  signed_by: "user-a", signed_at: "2026-01-06T00:00:00Z", statement: "statement-1", model_sha256: "d".repeat(64),
  content_sha256: SHA, rendered_sha256: { md: "e".repeat(64), html: "e".repeat(64), csv: "e".repeat(64) }, expires_at: null,
};

function stub(extra: Record<string, unknown> = {}) {
  return stubApi({
    "/modules": { body: modulesResponse([core]) },
    "/auth/me": { body: ME },
    "/cases/case-1": { body: {
      case_id: "case-1", title: "case-title-1", owner_id: "user-1", owner_name: "user-a", created_at: "2026-01-01T00:00:00Z",
      outcome: "open", outcome_note: null, outcome_at: null, history: [], notes: [],
      members: [{ user_id: "user-1", username: "user-a", roles: ["analyst"], owner: true }] } },
    "/cases/case-1/findings": { body: [] },
    "/cases/case-1/alerts": { body: [] },
    "/cases/case-1/references?offset=0&limit=20": { body: { case_id: "case-1", total: 0, offset: 0, items: [] } },
    "/cases/case-1/preserved": { body: [] },
    "/cases/case-1/preservation-requests": { body: [] },
    "/cases/case-1/reports": { body: [] },
    "/report-formats": { body: formats() },
    ...extra,
  } as Parameters<typeof stubApi>[0]);
}

async function panel() {
  renderAt("/cases/case-1");
  const heading = await screen.findByRole("heading", { name: "Report" });
  return within(heading.closest("section") as HTMLElement);
}

describe("case report", () => {
  it("previews Markdown as inert text and lists runs and findings as scopes", async () => {
    stub({ "/cases/case-1/report?profile=full&format=md": { body: draft("md", `# Report\n${EVIL}`) } });
    const p = await panel();
    await userEvent.click(p.getByRole("button", { name: "Preview" }));
    const pre = await p.findByLabelText("Report preview");
    expect(pre.tagName).toBe("PRE");
    expect(pre.textContent).toContain("<script>alert(1)</script>");
    expect(document.querySelector("script")).toBeNull();
    expect(p.getByText(/1 findings, 2 claims/)).toBeTruthy();
    const scope = p.getByLabelText("Scope");
    expect(within(scope).getByRole("option", { name: "Run job-1" })).toBeTruthy();
    expect(within(scope).getByRole("option", { name: "Finding fnd-1" })).toBeTruthy();
  });

  it("shows HTML only in a sandboxed frame without permissions", async () => {
    const html = `<!DOCTYPE html><html><body><p>&lt;script&gt;</p></body></html>`;
    stub({ "/cases/case-1/report?profile=external&format=html": { body: draft("html", html, "external") } });
    const p = await panel();
    await userEvent.selectOptions(p.getByLabelText("Format"), "html");
    await userEvent.selectOptions(p.getByLabelText("Redaction"), "external");
    await userEvent.click(p.getByRole("button", { name: "Preview" }));
    const frame = await p.findByTitle("Report preview");
    expect(frame.tagName).toBe("IFRAME");
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).toBe(html);
    // Sign-off needs a Full preview: redaction is chosen per export.
    await userEvent.type(p.getByLabelText("Reviewer statement"), "statement-1");
    expect((p.getByRole("button", { name: "Sign off" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("signs off with the previewed content hash and asks for a new preview when the case changed", async () => {
    const sent: unknown[] = [];
    let changed = true;
    stub({
      "/cases/case-1/report?profile=full&format=md": { body: draft("md", "text") },
      "POST /cases/case-1/reports": (init?: RequestInit) => {
        sent.push(JSON.parse(String(init?.body)));
        if (changed) {
          changed = false;
          return { status: 409, body: { code: "report_changed", message: "the report changed", detail: null } };
        }
        return { status: 201, body: VERSION };
      },
    });
    const p = await panel();
    await userEvent.click(p.getByRole("button", { name: "Preview" }));
    await p.findByLabelText("Report preview");
    await userEvent.type(p.getByLabelText("Reviewer statement"), "statement-1");
    await userEvent.click(p.getByRole("button", { name: "Sign off" }));
    expect(await p.findByText(/Preview again before signing off/)).toBeTruthy();
    await userEvent.click(p.getByRole("button", { name: "Sign off" }));
    expect(await p.findByText("Signed off as version 1.")).toBeTruthy();
    expect(sent[1]).toEqual({ job_id: null, finding_id: null, statement: "statement-1", content_sha256: SHA,
                              reconciliation_acknowledged: false });
  });

  it("shows the reconciliation and requires acknowledging omitted periods before sign-off (09C)", async () => {
    const sent: unknown[] = [];
    const d = draft("md", "text");
    d.model.runs = [{ job_id: "job-1", run_id: "run-1", reconciliation: {
      state: "available", reason: null, subject_days: 12, omitted_subject_days: 4, complete_gap_subject_days: 2,
      omitted_periods: [{ source_id: "src-1", start: "2026-01-02T00:00:00Z", end: "2026-01-04T00:00:00Z", cause: "budget", subjects: 2 }],
      unresolved_state: "available", unresolved_identities: 1, unresolved_by_reason: [{ reason: "shared_account", count: 1 }],
      needs_acknowledgement: true } }];
    stub({
      "/cases/case-1/report?profile=full&format=md": { body: d },
      "POST /cases/case-1/reports": (init?: RequestInit) => {
        sent.push(JSON.parse(String(init?.body)));
        return { status: 201, body: VERSION };
      },
    });
    const p = await panel();
    await userEvent.click(p.getByRole("button", { name: "Preview" }));
    const rec = within(await p.findByRole("region", { name: "Reconciliation before sign-off" }));
    expect(rec.getByText(/4 of 12 subject-days omitted, 2 by every source/)).toBeTruthy();
    expect(rec.getByText(/shared_account 1/)).toBeTruthy();
    expect(rec.getByText(/src-1: .* budget, 2 subjects/)).toBeTruthy();
    await userEvent.type(p.getByLabelText("Reviewer statement"), "statement-1");
    const button = p.getByRole("button", { name: "Sign off" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    await userEvent.click(p.getByLabelText(/I reviewed the omitted periods/));
    await userEvent.click(button);
    expect(await p.findByText("Signed off as version 1.")).toBeTruthy();
    expect(sent).toEqual([{ job_id: null, finding_id: null, statement: "statement-1", content_sha256: SHA,
                            reconciliation_acknowledged: true }]);
  });

  it("exports a signed version to a server download link", async () => {
    stub({
      "/cases/case-1/reports": { body: [VERSION] },
      "POST /reports/rpt-1/exports": { status: 201, body: {
        export_id: "exp-1", version_id: "rpt-1", case_id: "case-1", format: "csv", briefing: false, redaction: { profile: "external", exclude: [] },
        sha256: "f".repeat(64), created_at: "2026-01-07T00:00:00Z", expires_at: null, download: "/api/v1/exports/exp-1" } },
    });
    const p = await panel();
    const row = within(await p.findByRole("form", { name: "Export version 1" }));
    await userEvent.selectOptions(row.getByLabelText("Format"), "csv");
    await userEvent.selectOptions(row.getByLabelText("Redaction"), "external");
    await userEvent.click(row.getByRole("button", { name: "Export" }));
    const link = await row.findByRole("link", { name: /Download CSV \(external\)/ });
    expect(link.getAttribute("href")).toBe("/api/v1/exports/exp-1");
    expect(link.hasAttribute("download")).toBe(true);
  });

  it("offers only the formats the server can render", async () => {
    stub({ "/report-formats": { body: formats(["pdf"]) }, "/cases/case-1/reports": { body: [VERSION] } });
    const p = await panel();
    const row = within(await p.findByRole("form", { name: "Export version 1" }));
    await within(row.getByLabelText("Format")).findByRole("option", { name: "JSON" });
    const options = (el: HTMLElement) => within(el).getAllByRole("option").map((o) => o.textContent);
    const expected = ["Markdown", "HTML", "CSV", "JSON", "Word (DOCX)", "Excel (XLSX)"];
    expect(options(row.getByLabelText("Format"))).toEqual(expected);
    expect(options(p.getByRole("form", { name: "Report options" }).querySelector("select[id$='-format']") as HTMLElement))
      .toEqual(expected);
  });

  it("previews a briefing and offers a binary format as a server download", async () => {
    stub({ "/cases/case-1/report?profile=full&format=xlsx&briefing=true": { body: draft("xlsx", null, "full", true) } });
    const p = await panel();
    const form = within(p.getByRole("form", { name: "Report options" }));
    await within(form.getByLabelText("Format")).findByRole("option", { name: "Excel (XLSX)" });
    await userEvent.selectOptions(form.getByLabelText("Format"), "xlsx");
    await userEvent.click(form.getByLabelText("Briefing"));
    expect(p.getByText(/briefing keeps the summary, key findings and coverage limits/)).toBeTruthy();
    await userEvent.click(form.getByRole("button", { name: "Preview" }));
    const link = await p.findByRole("link", { name: "Download draft briefing" });
    expect(link.getAttribute("href")).toBe("/api/v1/cases/case-1/report/render?profile=full&format=xlsx&briefing=true");
    expect(p.queryByLabelText("Report preview")).toBeNull();
    expect(p.getByText(/1 findings, 2 claims/)).toBeTruthy();
  });

  it("exports a briefing of a signed version", async () => {
    const sent: unknown[] = [];
    stub({
      "/cases/case-1/reports": { body: [VERSION] },
      "POST /reports/rpt-1/exports": (init?: RequestInit) => {
        sent.push(JSON.parse(String(init?.body)));
        return { status: 201, body: {
          export_id: "exp-2", version_id: "rpt-1", case_id: "case-1", format: "pdf", briefing: true,
          redaction: { profile: "full", exclude: [] }, sha256: "f".repeat(64), created_at: "2026-01-07T00:00:00Z",
          expires_at: null, download: "/api/v1/exports/exp-2" } };
      },
    });
    const p = await panel();
    const row = within(await p.findByRole("form", { name: "Export version 1" }));
    await within(row.getByLabelText("Format")).findByRole("option", { name: "PDF" });
    await userEvent.selectOptions(row.getByLabelText("Format"), "pdf");
    await userEvent.click(row.getByLabelText("Briefing"));
    await userEvent.click(row.getByRole("button", { name: "Export" }));
    const link = await row.findByRole("link", { name: "Download PDF briefing (full)" });
    expect(link.getAttribute("href")).toBe("/api/v1/exports/exp-2");
    expect(sent).toEqual([{ format: "pdf", profile: "full", briefing: true }]);
  });
});
