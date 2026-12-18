// Manual alerts (15A). Types mirror backend/src/argus/api/alerts_routes.py and argus/alerts/store.py.
// Counts are measured by the server over the filtered alerts; nothing here is computed or estimated.

import type { EventRef, EvidenceStatus } from "./analysis";
import { request, type EventRow, type Interval, type SourceLink } from "./client";

const enc = encodeURIComponent;
const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });

export type AlertStatus = "draft" | "open" | "in_review" | "closed_valid" | "closed_benign" | "closed_insufficient_evidence";
export type AlertMode = "test" | "production";

export const STATUS_LABEL: Record<AlertStatus, string> = {
  draft: "Draft (local)",
  open: "Open",
  in_review: "In review",
  closed_valid: "Closed: valid",
  closed_benign: "Closed: benign",
  closed_insufficient_evidence: "Closed: insufficient evidence",
};

const CLOSED: AlertStatus[] = ["closed_valid", "closed_benign", "closed_insufficient_evidence"];
/** Mirrors argus.alerts.store.TRANSITIONS; the server enforces it. */
export const TRANSITIONS: Record<AlertStatus, AlertStatus[]> = {
  draft: ["in_review", ...CLOSED],
  open: ["in_review", ...CLOSED],
  in_review: CLOSED,
  closed_valid: ["in_review"],
  closed_benign: ["in_review"],
  closed_insufficient_evidence: ["in_review"],
};

export interface AlertNote {
  note_id: number;
  author: string;
  author_name: string;
  text: string;
  created_at: string;
}

export interface Alert {
  alert_id: string;
  case_id: string;
  job_id: string;
  finding_id: string | null;
  finding_version: number | null;
  origin: "manual" | "rule";
  rule_ref: string | null;
  author: string;
  author_name: string;
  reason: string;
  subject_ref: string | null;
  period: Interval;
  day: string; // YYYY-MM-DD (UTC)
  evidence: EventRef[];
  mode: AlertMode;
  status: AlertStatus;
  assignee: string | null;
  assignee_name: string | null;
  created_at: string;
  updated_at: string;
  notes: AlertNote[];
}

export interface AlertGroup {
  subject_ref: string | null;
  day: string;
  rule: string; // "manual" or a rule reference
  count: number;
  by_status: Partial<Record<AlertStatus, number>>;
  alerts: Alert[];
}

export interface AlertQueue {
  total: number;
  production_enabled: boolean;
  groups: AlertGroup[];
}

export interface AlertRefEvidence {
  ref: EventRef;
  status: EvidenceStatus;
  reason: string | null;
  link: SourceLink | null;
  event: EventRow | null;
}

export interface AlertEvidence {
  alert_id: string;
  job_id: string;
  total: number;
  offset: number;
  items: AlertRefEvidence[];
}

/** Exactly one basis: a finding (optionally a subset of its references) or a run with selected references. */
export type NewAlert = { reason: string; mode: AlertMode; evidence?: EventRef[] } & (
  | { finding_id: string; finding_version?: number }
  | { job_id: string; subject_ref?: string; period?: Interval }
);

export type BulkAction =
  | { action: "assign"; assignee: string | null }
  | { action: "status"; status: AlertStatus }
  | { action: "note"; text: string };

export interface BulkResult {
  action: string;
  succeeded: number;
  failed: number;
  results: { alert_id: string; ok: boolean; code: string | null }[];
}

export interface QueueFilters {
  case_id?: string;
  status?: AlertStatus[];
  assignee?: string; // user id, "me" or "unassigned"
  mode?: AlertMode;
}

function queueQuery(f: QueueFilters): string {
  const p = new URLSearchParams();
  if (f.case_id) p.set("case_id", f.case_id);
  for (const s of f.status ?? []) p.append("status", s);
  if (f.assignee) p.set("assignee", f.assignee);
  if (f.mode) p.set("mode", f.mode);
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const alertsApi = {
  queue: (f: QueueFilters, signal?: AbortSignal) => get<AlertQueue>(`/alerts${queueQuery(f)}`, signal),
  publication: (signal?: AbortSignal) => get<{ production_enabled: boolean }>("/alerts/publication", signal),
  create: (body: NewAlert) => request<Alert>("POST", "/alerts", { body }),
  evidence: (id: string, signal?: AbortSignal) => get<AlertEvidence>(`/alerts/${enc(id)}/evidence`, signal),
  assign: (id: string, assignee: string | null) => request<Alert>("POST", `/alerts/${enc(id)}/assign`, { body: { assignee } }),
  setStatus: (id: string, status: AlertStatus) => request<Alert>("POST", `/alerts/${enc(id)}/status`, { body: { status } }),
  addNote: (id: string, text: string) => request<Alert>("POST", `/alerts/${enc(id)}/notes`, { body: { text } }),
  bulk: (ids: string[], action: BulkAction) => request<BulkResult>("POST", "/alerts/bulk", { body: { alert_ids: ids, ...action } }),
  reviewers: (caseId: string, signal?: AbortSignal) =>
    get<{ user_id: string; username: string }[]>(`/cases/${enc(caseId)}/alert-reviewers`, signal),
};
