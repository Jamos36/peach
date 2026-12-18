// Local reports (17B). Types mirror backend/src/argus/reports/model.py and backend/src/argus/api/reports_routes.py.
// Only the fields the report panel reads are typed in detail; the full model is the server's.

import { request } from "./client";

const enc = encodeURIComponent;

export type ReportFormat = "md" | "html" | "csv";
export type ProfileName = "full" | "pseudonymized" | "external";
export const FORMATS: { value: ReportFormat; label: string }[] = [
  { value: "md", label: "Markdown" }, { value: "html", label: "HTML" }, { value: "csv", label: "CSV" },
];
export const PROFILES: { value: ProfileName; label: string; hint: string }[] = [
  { value: "full", label: "Full", hint: "Nothing excluded." },
  { value: "pseudonymized", label: "Pseudonymized", hint: "Subject identifiers replaced by labels." },
  { value: "external", label: "External", hint: "Subjects, record locators, preserved excerpts, notes and user names removed." },
];

export interface ReportScope {
  kind: "case" | "job" | "finding";
  case_id: string;
  job_id: string | null;
  finding_id: string | null;
}

export interface ReportTotals {
  runs: number;
  findings: number;
  claims: number;
  event_refs: number;
  evidence_live: number;
  evidence_preserved: number;
  evidence_unresolved: number;
  alerts: number;
  windows_gap: number;
  events_examined: number | null;
}

export interface ReportModel {
  kind: "report/1";
  scope: ReportScope;
  generated_at: string;
  redaction: { profile: string; exclude: string[] };
  runs: { job_id: string; run_id: string }[];
  findings: { finding_id: string; version: number; job_id: string }[];
  recommendations: string | null;
  totals: ReportTotals;
  sign_off: { reviewer: string; signed_at: string; statement: string; version: number } | null;
}

export interface ReportDraft {
  content_sha256: string;
  profiles: Record<string, string[]>;
  model: ReportModel;
  format: ReportFormat | null;
  rendered: string | null;
}

export interface ReportVersion {
  version_id: string;
  case_id: string;
  scope: ReportScope;
  version: number;
  signed_by: string;
  signed_at: string;
  statement: string;
  model_sha256: string;
  content_sha256: string;
  rendered_sha256: Record<ReportFormat, string>;
  expires_at: string | null;
}

export interface ReportExport {
  export_id: string;
  version_id: string;
  case_id: string;
  format: ReportFormat;
  redaction: { profile: string; exclude: string[] };
  sha256: string;
  created_at: string;
  expires_at: string | null;
  download: string;
}

export interface ScopeChoice {
  job_id?: string | null;
  finding_id?: string | null;
}

function query(scope: ScopeChoice, extra: Record<string, string>): string {
  const p = new URLSearchParams();
  if (scope.job_id) p.set("job_id", scope.job_id);
  if (scope.finding_id) p.set("finding_id", scope.finding_id);
  for (const [k, v] of Object.entries(extra)) p.set(k, v);
  return p.toString();
}

const c = (id: string) => `/cases/${enc(id)}`;

export const reportsApi = {
  draft: (caseId: string, scope: ScopeChoice, profile: ProfileName, format: ReportFormat, signal?: AbortSignal) =>
    request<ReportDraft>("GET", `${c(caseId)}/report?${query(scope, { profile, format })}`, { signal }),
  setRecommendations: (caseId: string, scope: ScopeChoice, text: string) =>
    request<{ scope: ReportScope; text: string | null }>("PUT", `${c(caseId)}/report/recommendations`,
      { body: { job_id: scope.job_id ?? null, finding_id: scope.finding_id ?? null, text } }),
  signOff: (caseId: string, scope: ScopeChoice, statement: string, contentSha256: string) =>
    request<ReportVersion>("POST", `${c(caseId)}/reports`, {
      body: { job_id: scope.job_id ?? null, finding_id: scope.finding_id ?? null, statement, content_sha256: contentSha256 },
    }),
  versions: (caseId: string, signal?: AbortSignal) => request<ReportVersion[]>("GET", `${c(caseId)}/reports`, { signal }),
  createExport: (versionId: string, format: ReportFormat, profile: ProfileName) =>
    request<ReportExport>("POST", `/reports/${enc(versionId)}/exports`, { body: { format, profile } }),
};
