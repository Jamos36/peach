// 10C: deep review, evidence refresh and budget stops. Types mirror backend/src/argus/api/{refresh_routes,
// summaries_routes (drill), discovery_routes (sequences, usage)}.py. Null is unknown, never zero.

import type { ChangePoint, EventRef, EvidenceStatus, Summary } from "./analysis";
import { request, type Interval } from "./client";

const enc = encodeURIComponent;
const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });

/** recorded: first retrieval (nothing to compare). Fingerprints are server-side keyed digests, never content. */
export type RefreshState = "recorded" | "unchanged" | "changed" | "expired" | "missing" | "unauthorized" | "unavailable";

export interface RefreshItem {
  ref: EventRef;
  status: EvidenceStatus;
  state: RefreshState;
  fingerprint: string | null;
  previous: string | null;
  reason: string | null;
}

export interface RefreshView {
  job_id: string;
  checked_at: string;
  items: RefreshItem[];
}

export interface DrillWindow {
  rollup: Summary;
  days: Summary[];
}

export interface DrillView {
  job_id: string;
  state: "available" | "expired" | "config_unset";
  reason: string | null;
  change_id: string;
  change: ChangePoint | null;
  subject_ref: string | null;
  before: DrillWindow | null;
  after: DrillWindow | null;
  change_day: Summary | null;
  live: "available" | "not_requested" | "config_unset" | "expired" | "unavailable";
  live_reason: string | null;
  sessions: Summary[];
  statement: string;
}

export interface RareSequence {
  tokens: string[];
  support_days: number;
  occurrences: number;
  days: string[];
  refs: EventRef[];
}

export interface SequencesView {
  job_id: string;
  state: "available" | "not_run" | "sequences_unset" | "config_unset";
  run: {
    job_id: string;
    selection: { eligible: number; selected: string[]; sampled: boolean; method: string };
    reads: { day: string; state: "mined" | "truncated" | "unavailable" | "outside_scope"; events: number; reason: string | null }[];
    subjects: {
      subject_ref: string; days: number; events: number; status: "mined" | "limited_history";
      rare: RareSequence[]; rare_total: number; rare_truncated: boolean;
    }[];
    unresolved_events: number;
  } | null;
}

export interface UsageView {
  job_id: string;
  totals: { requests: number; input_tokens: number; output_tokens: number; tool_calls: number; model_ms: number; unmeasured_requests: number };
  budget: { tokens: number | null; requests: number | null; tokens_remaining: number | null; requests_remaining: number | null };
}

export const review = {
  refresh: (job: string, refs: EventRef[], previous: { ref: EventRef; fingerprint: string }[]) =>
    request<RefreshView>("POST", `/investigations/${enc(job)}/evidence/refresh`, { body: { refs, previous } }),
  /** Stored summaries only (live=false): a deep review never reads the source on its own. */
  drill: (job: string, changeId: string, signal?: AbortSignal) =>
    get<DrillView>(`/investigations/${enc(job)}/changes/${enc(changeId)}/drill?live=false`, signal),
  sequences: (job: string, signal?: AbortSignal) => get<SequencesView>(`/investigations/${enc(job)}/sequences`, signal),
  usage: (job: string, signal?: AbortSignal) => get<UsageView>(`/investigations/${enc(job)}/usage`, signal),
};

export type { Interval };
