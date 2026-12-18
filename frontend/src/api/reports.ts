// Local reports (17B, 17C). Types mirror backend/src/argus/reports/model.py and backend/src/argus/api/reports_routes.py and backend/src/argus/reports/formats.py.
// Only the fields the report panel reads are typed in detail; the full model is the server's.

import { request } from "./client";

const enc = encodeURIComponent;

export type ReportFormat = "md" | "html" | "csv" | "json" | "pdf" | "docx" | "xlsx";
export type ProfileName = "full" | "pseudonymized" | "external";

/** A report format and whether this server can render it (17C). Unavailable formats are never offered. */
export interface ReportFormatInfo {
  format: ReportFormat;
  label: string;
  extension: string;
  content_type: string;
  previewable: boolean;
  available: boolean;
  reason: string | null;
}

/** Offered until the server's list arrives (or if it cannot be read): the 17B formats, which are always rendered. */
export const BASE_FORMATS: ReportFormatInfo[] = ([["md", "Markdown"], ["html", "HTML"], ["csv", "CSV"]] as const).map(
  ([format, label]) => ({ format, label, extension: format, content_type: "", previewable: true, available: true, reason: null }));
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

/** 09C reconciliation summary of a run (argus.evaluation.reconcile), shown before sign-off. Counts only. */
export interface ReconciliationSummary {
  state: "available" | "expired" | "unavailable";
  reason: string | null;
  subject_days: number | null;
  omitted_subject_days: number | null; // null: unknown
  complete_gap_subject_days: number | null;
  omitted_periods: { source_id: string | null; start: string; end: string; cause: string; subjects: number }[];
  unresolved_state: string | null;
  unresolved_identities: number | null;
  unresolved_by_reason: { reason: string; count: number }[];
  needs_acknowledgement: boolean;
}

export interface ReportModel {
  kind: "report/1";
  scope: ReportScope;
  generated_at: string;
  redaction: { profile: string; exclude: string[] };
  runs: { job_id: string; run_id: string; reconciliation?: ReconciliationSummary | null }[];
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
  briefing: boolean;
  rendered: string | null; // null for formats that cannot be previewed (PDF, DOCX, XLSX): download them instead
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
  rendered_sha256: Record<string, string>; // "md", "briefing:md", ... for every format enabled at sign-off
  expires_at: string | null;
}

export interface ReportExport {
  export_id: string;
  version_id: string;
  case_id: string;
  format: ReportFormat;
  briefing: boolean;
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

function draftQuery(scope: ScopeChoice, profile: ProfileName, format: ReportFormat, briefing: boolean): string {
  return query(scope, { profile, format, ...(briefing ? { briefing: "true" } : {}) });
}

export const reportsApi = {
  formats: (signal?: AbortSignal) => request<ReportFormatInfo[]>("GET", "/report-formats", { signal }),
  draft: (caseId: string, scope: ScopeChoice, profile: ProfileName, format: ReportFormat, briefing = false, signal?: AbortSignal) =>
    request<ReportDraft>("GET", `${c(caseId)}/report?${draftQuery(scope, profile, format, briefing)}`, { signal }),
  /** Server download of the draft rendering (any format); the server re-checks access. */
  draftDownload: (caseId: string, scope: ScopeChoice, profile: ProfileName, format: ReportFormat, briefing: boolean) =>
    `/api/v1${c(caseId)}/report/render?${draftQuery(scope, profile, format, briefing)}`,
  setRecommendations: (caseId: string, scope: ScopeChoice, text: string) =>
    request<{ scope: ReportScope; text: string | null }>("PUT", `${c(caseId)}/report/recommendations`,
      { body: { job_id: scope.job_id ?? null, finding_id: scope.finding_id ?? null, text } }),
  signOff: (caseId: string, scope: ScopeChoice, statement: string, contentSha256: string, reconciliationAcknowledged = false) =>
    request<ReportVersion>("POST", `${c(caseId)}/reports`, {
      body: {
        job_id: scope.job_id ?? null, finding_id: scope.finding_id ?? null, statement, content_sha256: contentSha256,
        reconciliation_acknowledged: reconciliationAcknowledged,
      },
    }),
  versions: (caseId: string, signal?: AbortSignal) => request<ReportVersion[]>("GET", `${c(caseId)}/reports`, { signal }),
  createExport: (versionId: string, format: ReportFormat, profile: ProfileName, briefing = false) =>
    request<ReportExport>("POST", `/reports/${enc(versionId)}/exports`, { body: { format, profile, briefing } }),
};
