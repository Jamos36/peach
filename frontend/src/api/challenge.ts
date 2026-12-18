// 08C: finding challenge and verification (argus/api/challenge_routes.py). Every change writes a new finding
// version; base_version must be the latest (409 version_conflict otherwise).

import type { EventRef, FindingView } from "./analysis";
import { request, type Interval } from "./client";

const enc = encodeURIComponent;

export type Verdict = "supported" | "contradicted" | "unsupported" | "unresolved";

export interface RefCheck {
  ref: EventRef;
  state: "live" | "preserved" | "unresolved";
  reason: string | null;
  timestamp: string | null;
}

export interface ClaimOutcome {
  claim: number;
  text: string;
  deterministic: { claim: number; outcome: "passed" | "contradicted" | "unresolved"; reasons: string[]; notes: string[] };
  model: { claim: number; verdict: Verdict; event_refs: EventRef[]; note: string; reason: string | null } | null;
  final: Verdict | "passed";
  reason: string | null;
  action: "removed" | "labeled_unresolved" | "labeled_supported" | "unchanged" | "override_kept";
}

export interface ChallengeDraft {
  verdicts: { claim: number; verdict: Verdict; event_refs: EventRef[]; note: string; reason: string | null }[];
  conflicting_evidence: { text: string; event_refs: EventRef[] }[];
  dropped_conflicts: number;
  alternative_explanations: string[];
  uncertainty: string;
  scope_violations: { tool: string; code: string }[];
  events_retrieved: number;
  model_provenance: { provider: string; model: string };
}

export interface ChallengeRecord {
  record_id: string;
  finding_id: string;
  kind: "challenge" | "deepen" | "decision" | "reject";
  base_version: number;
  result_version: number | null;
  analyst: string;
  at: string;
  reason: string | null;
  consequential: string[];
  interval: Interval | null;
  requested: [number, number] | null;
  clipped: boolean;
  context: { source_id: string; interval: Interval; events: number | null; complete: boolean }[];
  refs: RefCheck[];
  outcomes: ClaimOutcome[];
  model: { state: "complete" | "unavailable" | "failed" | "not_configured" | "cancelled" | "busy"; reason: string | null; draft: ChallengeDraft | null } | null;
  decision: { claim: number; target: "active" | "removed"; decision: Decision; text: string | null; period: Interval | null } | null;
}

export interface ChallengesView {
  finding_id: string;
  latest_version: number;
  consequential: string[];
  model: { available: boolean; reason: string | null };
  deepen: { max_days: number; remaining: number } | null;
  records: ChallengeRecord[];
}

export interface ChallengeResult {
  record: ChallengeRecord;
  finding: FindingView;
}

export type Decision = "accept" | "remove" | "unresolved" | "correct";

export interface DecisionBody {
  base_version: number;
  decision: Decision;
  reason: string;
  target?: "active" | "removed";
  text?: string;
  period?: Interval;
}

const post = <T>(path: string, body: unknown) => request<T>("POST", path, { body });

export const challengeApi = {
  list: (fid: string, signal?: AbortSignal) => request<ChallengesView>("GET", `/findings/${enc(fid)}/challenges`, { signal }),
  challenge: (fid: string, base_version: number, reason?: string) =>
    post<ChallengeResult>(`/findings/${enc(fid)}/challenge`, { base_version, ...(reason ? { reason } : {}) }),
  decide: (fid: string, idx: number, body: DecisionBody) => post<ChallengeResult>(`/findings/${enc(fid)}/claims/${idx}/decision`, body),
  reject: (fid: string, base_version: number, reason: string) => post<ChallengeResult>(`/findings/${enc(fid)}/reject`, { base_version, reason }),
  deepen: (fid: string, body: { base_version: number; before: number; after: number; reason: string }) =>
    post<ChallengeResult>(`/findings/${enc(fid)}/deepen`, body),
};
