// Case management and evidence preservation (17A). Types mirror backend/src/argus/api/cases_routes.py,
// argus/cases/manage.py and argus/cases/preservation.py.

import type { Alert } from "./alerts";
import type { EventRef } from "./analysis";
import { request, type EventRow, type SourceLink } from "./client";

const enc = encodeURIComponent;
const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });

export type Outcome = "open" | "closed_substantiated" | "closed_unsubstantiated" | "closed_insufficient_evidence" | "closed_other";
export type ClosedOutcome = Exclude<Outcome, "open">;

export const OUTCOME_LABEL: Record<Outcome, string> = {
  open: "Open",
  closed_substantiated: "Closed: substantiated",
  closed_unsubstantiated: "Closed: unsubstantiated",
  closed_insufficient_evidence: "Closed: insufficient evidence",
  closed_other: "Closed: other",
};

export interface CaseMember {
  user_id: string;
  username: string;
  roles: string[];
  owner: boolean;
}

export interface CaseHistoryEntry {
  at: string;
  actor: string;
  actor_name: string;
  kind: "created" | "member_added" | "member_removed" | "owner_changed" | "closed" | "reopened";
  subject_user: string | null;
  subject_name: string | null;
  detail: string | null;
}

export interface CaseNote {
  note_id: number;
  author: string;
  author_name: string;
  text: string;
  corrects: number | null;
  created_at: string;
}

export interface CaseDetail {
  case_id: string;
  title: string;
  owner_id: string;
  owner_name: string;
  created_at: string;
  outcome: Outcome;
  outcome_note: string | null;
  outcome_at: string | null;
  members: CaseMember[];
  history: CaseHistoryEntry[];
  notes: CaseNote[];
}

export interface MemberCandidate {
  user_id: string;
  username: string;
  roles: string[];
}

export type ReferenceState = "live" | "preserved" | "unresolved";

export interface CaseReference {
  job_id: string;
  ref: EventRef;
  cited_by: { findings: string[]; alerts: string[] };
  state: ReferenceState;
  reason: string | null;
  live_until: string | null;
  preserved: { evidence_id: string; sha256: string | null; retained_at: string; expires_at: string | null } | null;
  pending_request: string | null;
  link: SourceLink | null;
  event: EventRow | null;
}

export interface ReferencePage {
  case_id: string;
  total: number;
  offset: number;
  items: CaseReference[];
}

export interface IntegrityCheck {
  evidence_id: string;
  stored_sha256: string | null;
  computed_sha256: string;
  canonical: boolean;
  intact: boolean;
}

export interface RetainedEvidence {
  evidence_id: string;
  case_id: string;
  kind: string; // "excerpt/1" (preserved record excerpt) or "summary/1" (retained summary)
  sha256: string | null;
  retained_by: string;
  retained_by_name: string;
  authorized_by: string | null;
  authorized_by_name: string | null;
  request_id: string | null;
  reason: string;
  retained_at: string;
  expires_at: string | null;
  body: Record<string, unknown> | null;
  integrity: IntegrityCheck;
}

export type RequestState = "pending" | "authorizing" | "preserved" | "refused" | "failed" | "withdrawn";

export interface PreservationRequest {
  request_id: string;
  case_id: string;
  job_id: string;
  ref: EventRef;
  finding_id: string | null;
  alert_id: string | null;
  reason: string;
  requested_by: string;
  requested_by_name: string;
  requested_at: string;
  state: RequestState;
  decided_by: string | null;
  decided_by_name: string | null;
  decided_at: string | null;
  decision_note: string | null;
  failure_code: string | null;
  evidence_id: string | null;
}

const c = (id: string) => `/cases/${enc(id)}`;

export const casesApi = {
  detail: (id: string, signal?: AbortSignal) => get<CaseDetail>(c(id), signal),
  candidates: (id: string, signal?: AbortSignal) => get<MemberCandidate[]>(`${c(id)}/member-candidates`, signal),
  addMember: (id: string, userId: string) => request<CaseDetail>("POST", `${c(id)}/members`, { body: { user_id: userId } }),
  removeMember: (id: string, userId: string) => request<CaseDetail>("DELETE", `${c(id)}/members/${enc(userId)}`),
  transferOwner: (id: string, userId: string) => request<CaseDetail>("POST", `${c(id)}/owner`, { body: { user_id: userId } }),
  close: (id: string, outcome: ClosedOutcome, note: string | null) =>
    request<CaseDetail>("POST", `${c(id)}/outcome`, { body: { outcome, note } }),
  reopen: (id: string, reason: string) => request<CaseDetail>("POST", `${c(id)}/reopen`, { body: { reason } }),
  addNote: (id: string, text: string, corrects: number | null) =>
    request<CaseDetail>("POST", `${c(id)}/notes`, { body: { text, corrects } }),
  alerts: (id: string, signal?: AbortSignal) => get<Alert[]>(`${c(id)}/alerts`, signal),
  references: (id: string, offset: number, signal?: AbortSignal) =>
    get<ReferencePage>(`${c(id)}/references?offset=${offset}&limit=20`, signal),
  preserved: (id: string, signal?: AbortSignal) => get<RetainedEvidence[]>(`${c(id)}/preserved`, signal),
  verify: (evidenceId: string) => request<IntegrityCheck>("POST", `/evidence/${enc(evidenceId)}/verify`),
  requests: (id: string, signal?: AbortSignal) => get<PreservationRequest[]>(`${c(id)}/preservation-requests`, signal),
  requestPreservation: (id: string, jobId: string, ref: EventRef, reason: string) =>
    request<PreservationRequest>("POST", `${c(id)}/preservation-requests`, { body: { job_id: jobId, ref, reason } }),
  withdraw: (requestId: string) => request<PreservationRequest>("POST", `/preservation-requests/${enc(requestId)}/withdraw`),
  pending: (signal?: AbortSignal) => get<PreservationRequest[]>("/preservation-requests/pending", signal),
  authorize: (requestId: string, note: string | null) =>
    request<PreservationRequest>("POST", `/preservation-requests/${enc(requestId)}/authorize`, { body: { note } }),
  refuse: (requestId: string, note: string) =>
    request<PreservationRequest>("POST", `/preservation-requests/${enc(requestId)}/refuse`, { body: { note } }),
};
