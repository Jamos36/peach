// 16A/16B assistant: contextual questions (argus/api/conversation_routes.py) and typed plan proposals
// (argus/api/assistant_routes.py). Nothing here is stored by the server or written to browser storage: the
// conversation lives in page memory only.

import type { EventRef } from "./analysis";
import { request, type Interval, type Investigation, type Scope, type SourceLink } from "./client";

const enc = encodeURIComponent;

export interface AskContext {
  window?: Interval;
  finding_id?: string;
}

export interface AskBody {
  case_id: string;
  job_id?: string;
  question: string;
  context: AskContext;
}

export interface ToolArguments {
  source_id: string | null;
  start: string | null;
  end: string | null;
  subject: string | null;
  event_id: string | null;
  cursor: string | null;
  page_size: number | null;
}

/** One structured tool call of the scoped session (query inspection). There are no free-form queries. */
export interface ToolCall {
  seq: number;
  tool: string;
  arguments: ToolArguments;
  outcome: "ok" | "refused" | "error";
  code: string | null;
  events: number | null;
  event_ids: string[];
  withheld: number | null;
  truncated: boolean | null;
  next_page: boolean | null;
  count: number | null;
}

export interface Citation {
  id: string;
  ref: EventRef;
  status: string; // at answer time: found | expired | not_found | unauthorized | unavailable | outside_scope
  link: SourceLink;
}

export interface AskUsage {
  requests: number;
  input_tokens: number;
  output_tokens: number;
  tool_calls: number;
  unmeasured_requests: number;
}

export interface AskView {
  state: "answer" | "clarification" | "unavailable" | "failed" | "refused" | "cancelled" | "busy";
  reason: string | null;
  temporary: true;
  scope: { job_id: string; interval: Interval; source_ids: string[]; subject_ids: string[]; narrowed: boolean; finding_id: string | null } | null;
  answer: { label: "hypothesis"; text: string; uncertainty: string; citations: Citation[] } | null;
  activity: ToolCall[];
  usage: AskUsage | null;
  model_provenance: { provider: string; model: string } | null;
}

/** The plan exactly as proposed. Sent back unchanged on launch (the server compares its hash). */
export interface ProposedPlan {
  case_id: string;
  scope_id: string | null;
  subject_ids: string[];
  source_ids: string[];
  interval: Interval;
  modules: string[];
  analysis_mode: string;
  budgets: Record<string, number | null>;
  retention: Record<string, number | null>;
  test: boolean;
  purpose: string;
}

export interface ScopeDelta {
  base_scope_id: string | null;
  base_status: string | null;
  added_subject_ids: string[];
  added_source_ids: string[];
  interval_before: Interval | null;
  interval_after: Interval | null;
  reasons: string[];
  empty?: boolean;
}

export interface PlanCost {
  windows: number;
  rows: number | null;
  transfer_bytes: number | null;
  queries: number | null;
  tokens: number | null;
  unknown: string[];
  sources: { source_id: string; windows: number; rows: number | null; transfer_bytes: number | null; queries: number | null; unknown: string[]; truncated: boolean }[];
  unavailable_sources: { source_id: string; code: string }[];
}

export interface PlanProposal {
  proposal_id: string;
  outcome: "in_scope" | "scope_change";
  plan: ProposedPlan;
  plan_hash: string;
  scope_delta: ScopeDelta;
  cost: PlanCost | null;
  changes: { field: string; default: unknown; proposed: unknown }[];
  expires_at: string;
  model_provenance: { provider: string; model: string };
  launch_token: string | null;
}

export interface PlanView {
  state: "proposal" | "clarification" | "rejected" | "unavailable" | "failed";
  reason: string | null;
  missing: string[];
  rejected: { code: string; ids: string[] }[];
  proposal: PlanProposal | null;
}

export const assistant = {
  ask: (body: AskBody, requestId: string, signal?: AbortSignal) =>
    request<AskView>("POST", "/assistant/ask", { body, headers: { "Inference-Request-Id": requestId }, signal }),
  cancel: (requestId: string) => request<{ request_id: string; cancelled: number }>("POST", `/inference/requests/${enc(requestId)}/cancel`),
  plan: (caseId: string, text: string, signal?: AbortSignal) =>
    request<PlanView>("POST", "/assistant/plan", { body: { case_id: caseId, request: text }, signal }),
  launch: (proposalId: string, launchToken: string, plan: ProposedPlan, key: string) =>
    request<Investigation>("POST", `/assistant/plan/${enc(proposalId)}/launch`, {
      body: { launch_token: launchToken, plan }, headers: { "Idempotency-Key": key },
    }),
  requestScope: (proposalId: string, validUntil: string) =>
    request<Scope>("POST", `/assistant/plan/${enc(proposalId)}/request-scope`, { body: { valid_until: validUntil } }),
};
